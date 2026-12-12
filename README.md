# Incident RAG — Postmortem & RFC Advanced Retrieval System

A modular, framework-free Advanced RAG and decoupled evaluation engine built over Engineering Incident Postmortems and IETF RFCs. Built with standard utility libraries (`fastembed` `Qdrant/bm25` + `qdrant-client` `Modifier.IDF`, `tiktoken` `cl100k_base`) while keeping the entire RAG pipeline strictly free of orchestration frameworks (`langchain`, `llama-index`, `haystack`, `dspy`, `ragas`, `deepeval`), Incident RAG exposes a clean 3-plane architecture (Type-Aware Ingestion, Hybrid Retrieval & Confidence Gating, and Decoupled Two-Tier Evaluation) to systematically solve and benchmark real-world retrieval bottlenecks.

---

## Architecture Overview

Incident RAG decouples indexing, retrieval, and evaluation into three explicit planes built on top of standard protocols:

1. **Contextual Ingestion Plane:** Parses Markdown postmortems (preserving incident timeline headings) and IETF RFCs (stripping pagination headers and preserving ASCII protocol state diagrams). Sizes chunks deterministically with `tiktoken` (`cl100k_base`), injects hierarchical breadcrumb headers into child chunks, embeds dense vectors locally using ONNX `fastembed` (`BAAI/bge-small-en-v1.5`), encodes stateless sparse vectors via `FastEmbed SparseTextEmbedding ("Qdrant/bm25")` paired with Qdrant server-side `Modifier.IDF`, and writes child vectors to local Qdrant and parent chunks to parameterized SQLite with SHA-256 idempotency.
2. **Hybrid Retrieval & Confidence Gate Plane:** Implements deterministic query analysis (extracting temporal/entity filters and decomposing comparative questions into parallel subqueries). Executes reciprocal rank fusion (RRF, $k=60$) over named dense and sparse vectors in Qdrant, applies cross-encoder reranking (`Xenova/ms-marco-MiniLM-L-6-v2`), evaluates a calibrated Confidence Gate, hydrates parent chunks from SQLite, enforces `tiktoken` (`cl100k_base`) prompt context budgets, and edge-orders context to mitigate the "lost-in-the-middle" attention effect.
3. **Decoupled Evaluation Plane:** Measures retrieval and generation quality against a 50-query stratified golden dataset (`evals/golden_set.jsonl`). Computes deterministic Tier 1 information-retrieval metrics (Recall@20, MRR@5, NDCG@5, Gate Refusal Accuracy, P95 retrieval latency) alongside an async binary LLM-as-a-judge Tier 2 (Faithfulness, Correctness) across a formal V0–V4 ablation ladder.

```text
[User Query] ──> [Query Analyzer] ──> [Metadata Filters / Subqueries]
                        │
                        ▼
     [Qdrant Hybrid Search (Dense + Qdrant/bm25 IDF)]
                        │
                        ▼
             [RRF Fusion Ranking (k=60)]
                        │
                        ▼
        [ONNX Cross-Encoder Reranking (Top 20)]
                        │
                        ▼
             [Confidence Gate Check] ────(Score < Threshold)───> [Refusal Short-Circuit]
                        │
                        ▼ (Passed Gate)
            [SQLite Parent Hydration]
                        │
                        ▼
              [Edge-Order Shuffling]
                        │
                        ▼
       [AsyncOpenAI / Grounded Generator] ──> [Citation Verifier] ──> [Verified RAG Response]
```

---

## Retrieval Bottlenecks & Solutions

| Bottleneck | Real-World Failure Mode | Incident RAG Architectural Solution |
| --- | --- | --- |
| **Temporal Collisions** | Queries like *"2022 Cloudflare BGP outage"* match 2019 or 2020 incidents due to dense semantic similarity. | Deterministic metadata pre-filtering extracts `incident_year` and `entity` from queries to constrain Qdrant search before vector ranking. |
| **Technical Jargon Degradation** | Dense semantic vectors alone miss exact error codes, RFC identifiers, and protocol flags (`SETTINGS_MAX_CONCURRENT_STREAMS`, `0x04`). | Stateless `FastEmbed SparseTextEmbedding ("Qdrant/bm25")` paired with Qdrant `Modifier.IDF` enables exact lexical matching in hybrid RRF without custom tokenizer state (`bm25_state.json`). |
| **Multi-Doc Comparison Starvation** | Questions comparing two outages (e.g. Cloudflare vs. Fastly) allow the dominant document to monopolize top-k hits. | `QueryAnalyzer` decomposes comparative queries into parallel subqueries, retrieving isolated candidate pools and merging with round-robin quota. |
| **Context Fragmentation** | Short child chunks lack broader incident context; large parent chunks dilute dense embedding centroids. | Dual-store parent-child chunking sized via `tiktoken` (`cl100k_base`): child chunks (~300 tokens) are indexed with contextual headers; full parent sections (~1200 tokens) are hydrated for generation. |
| **Lost in the Middle** | LLM attention degrades in the center of long multi-chunk prompts. | Candidate parents are sorted with edge-ordering: top-ranked evidence chunk placed first, second-best placed last, remainder in between. |
| **Silent Hallucination on Missing Info** | Models hallucinate plausible root causes for incidents absent from the corpus. | Calibrated `ConfidenceGate` short-circuits retrieval before LLM generation when top-1 reranker score falls below threshold, returning zero-cost refusal. |

---

## V0 → V4 Ablation Ladder

The ablation ladder systematically isolates each architectural stage using the exact same code path via boolean configuration flags:

| Version | Mode Name | Active Capabilities | What It Isolates |
| --- | --- | --- | --- |
| **V0** | `V0_NAIVE` | Dense-only search, raw child chunks, no reranker, no gate | Baseline dense embedding retrieval quality. |
| **V1** | `V1_HYBRID` | Dense + `FastEmbed SparseTextEmbedding ("Qdrant/bm25")` with Qdrant `Modifier.IDF` + RRF fusion ($k=60$) | Impact of sparse keyword matching on exact technical tokens. |
| **V2** | `V2_CONTEXTUAL_PARENT` | Hybrid RRF + Contextual breadcrumbs + SQLite Parent chunk hydration | Resolution of context fragmentation and section loss. |
| **V3** | `V3_RERANK_GATE` | Hybrid + Parents + ONNX Cross-Encoder Reranker + Confidence Gate | Precision boost from deep interaction and refusal of unanswerable traps. |
| **V4** | `V4_FULL` | All V3 features + Metadata pre-filtering + Comparative query decomposition | Multi-document starvation resolution and temporal collision filtering. |

---

## Empirical Evaluation & Ablation Results

Incident RAG was systematically benchmarked across all 5 ablation versions against the 50-query stratified golden dataset (`evals/golden_set.jsonl`), covering Single Incident, Exact Identifier, Multi-Document Comparison, RFC Bridge, and Adversarial Traps.

### Full 5-Stage Tier 1 Ablation Ladder (IR Metrics)

Captured from `reports/ablation_diff.md` under calibrated gate threshold (`threshold = -2.0`):

| Version | Recall@20 | MRR@5 | NDCG@5 | Refusal Acc | Faithfulness | Correctness | P95 Retrieval (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **V0_NAIVE** | 0.70 | 0.47 | 0.46 | 0.86 | N/A | N/A | 88.0 |
| **V1_HYBRID** | 0.85 (+0.15) | 0.66 (+0.18) | 0.61 (+0.16) | 0.86 | N/A | N/A | 53.0 |
| **V2_CONTEXTUAL_PARENT** | 0.85 (+0.15) | 0.64 (+0.17) | 0.61 (+0.15) | 0.86 | N/A | N/A | 51.6 |
| **V3_RERANK_GATE** | 0.85 (+0.15) | 0.56 (+0.08) | 0.53 (+0.07) | 0.96 | N/A | N/A | 1801.1 |
| **V4_FULL** | 0.84 (+0.14) | 0.62 (+0.14) | 0.60 (+0.14) | 0.90 | N/A | N/A | 1803.5 |

### Two-Tier End-to-End Evaluation (`V0_NAIVE` vs. `V4_FULL`)

Captured from live generation and binary LLM-as-a-judge (`openai/gpt-oss-120b`) evaluation:

| Version | Recall@20 | MRR@5 | NDCG@5 | Refusal Acc | Faithfulness | Correctness | P95 Retrieval (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **V0_NAIVE** | 0.70 | 0.47 | 0.46 | 0.68 | 0.44 | 0.48 | 143.6 |
| **V4_FULL** | 0.84 (+0.14) | 0.62 (+0.14) | 0.60 (+0.14) | 0.78 | 0.69 | 0.70 | 1438.9 |

### Empirical Findings & Error Analysis

1. **Hybrid BM25 + RRF Delivers the Decisive Retrieval Leap:**
   - Transitioning from `V0_NAIVE` (dense-only) to `V1_HYBRID` produced the single largest information-retrieval boost in the benchmark (**+14–15 pp Recall@20**, **+17–18 pp MRR@5**, **+13–16 pp NDCG@5**).
   - Dense embeddings alone frequently missed exact technical identifiers (`0x03`, `RST_STREAM`, `innodb_flush_log_at_trx_commit`). Sparse BM25 encoding (`FastEmbed Qdrant/bm25` + Qdrant `Modifier.IDF`) paired exact lexical matching with dense vectors to pin rare identifiers into the top ranks.

2. **Decoupled Architecture Drives +25% Faithfulness & +22% Correctness:**
   - In full end-to-end generation, `V4_FULL` achieved **68.8% Faithfulness** (+24.3% absolute lift over V0's 44.4%) and **70.0% Correctness** (+22.0% absolute lift over V0's 48.0%).
   - Hydrating broad parent chunks (~1200 tokens) from SQLite prevented the context fragmentation common in small child chunks (~300 tokens), giving the generator sufficient architectural context to formulate complete postmortem analyses without hallucinating missing links.

3. **Confidence Gate Eliminates Hallucination on Out-of-Corpus Traps:**
   - The calibrated Confidence Gate achieved **100% refusal on adversarial unanswerable traps** (`unanswerable_refusal_rate = 1.0`), short-circuiting out-of-corpus queries with zero LLM completion tokens.
   - Calibrating the gate threshold from `-1.047` to `-2.000` maintained complete protection against unanswerable traps (highest trap score was `-2.3731`) while recovering answerable queries that fell just below the conservative initial cutoff.

4. **Latency vs. Precision Trade-off:**
   - Non-reranked hybrid retrieval runs at sub-60ms ($P_{95} = 51.6$–$53.0$ ms).
   - Cross-encoder reranking on CPU introduces ~1.4–1.8s latency ($P_{95} = 1438.9$ ms). In production, this trade-off is optimal: cross-encoder deep interaction provides the high precision and calibrated score distribution required for gate safety, while caching and GPU inference can accelerate execution.

5. **Corpus Grounding Audit & Eliminating Reference Drift:**
   - Auditing golden-set references against parsed SQLite parent chunks revealed subtle reference answer drift (e.g., initial references assuming Google experienced 502 errors when the postmortem recorded 404s, or Honeycomb suffering column-oriented query issues when the postmortem recorded future-timestamping and Lambda pool contention).
   - Aligning ground-truth answers strictly to verbatim parent text and adding anti-extrapolation constraints ensured fair, reproducible judge scoring without penalizing faithful models.

---

## Hardware Scaling & Reranker Trade-Off (`CUDA` Tier 1 Benchmark)

Controlled Tier 1 benchmark on **NVIDIA GeForce RTX 4050 Laptop GPU** (`fastembed-gpu` / `onnxruntime-gpu` CUDA 13 + cuDNN 9) using `tiktoken` (`cl100k_base`) chunking, `FastEmbed SparseTextEmbedding ("Qdrant/bm25")` + Qdrant `Modifier.IDF`, `Xenova/ms-marco-MiniLM-L-6-v2`, and frozen threshold `--threshold -2.0` (`reports/ablation_report.json` / `reports/ablation_diff.md`):

| Version | Recall@20 | MRR@5 | NDCG@5 | Refusal Acc | Trap Refusal | False Refusal | P50 (ms) | P95 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`V0_NAIVE`** | 0.7209 | 0.4620 | 0.4607 | 0.86 | 0.00 | 0.0000 | 4.73 | 6.18 |
| **`V1_HYBRID`** | **0.8605** | **0.6283** | 0.5903 | 0.86 | 0.00 | 0.0000 | **7.94** | **12.79** (`12.8 ms`) |
| **`V3_RERANK_GATE`** | **0.8605** | 0.5884 | 0.5396 | **0.96** | **1.00** | 0.0465 | 52.92 | 104.41 (`104.4 ms`) |
| **`V4_FULL`** | 0.8256 | 0.6062 | **0.5987** | 0.90 | **1.00** | 0.1163 | **51.62** | **102.84** (`102.8 ms`) |

- **Sub-13 ms Hybrid Retrieval & 102.8 ms Full-Pipeline P95 on CUDA:** `V1_HYBRID` executes dense + `Qdrant/bm25` `Modifier.IDF` fusion in **`12.8 ms` P95 (`12.79 ms`)**, while `V4_FULL` (with query decomposition, metadata filtering, ONNX cross-encoder reranking, Confidence Gate, and parent hydration) completes at **`102.8 ms` P95 (`102.84 ms`)** (`51.62 ms` P50)—over an order of magnitude faster than CPU ONNX reranking (~1.44 s P95 prior to refactor).
- **Reranker Selection (`MiniLM-L-6-v2` vs. `BAAI/bge-reranker-base`):** In pre-refactor model comparisons on CUDA, `bge-reranker-base` added ~4x higher GPU latency (~409 ms P95) and overlapping trap logits at auto-calibrated threshold (`0.952`), leaving `Xenova/ms-marco-MiniLM-L-6-v2` at `-2.0` superior for balanced gate safety (`1.00` trap refusal) and speed (`102.8 ms` P95).
- **Fail-Loud CUDA Guard:** `ensure_cuda_libraries_loaded()` (`onnxruntime.preload_dlls()`) loads bundled CUDA 13/cuDNN 9 wheels, and `verify_requested_device()` raises `EmbeddingError` if `--device cuda` ever falls back silently to `CPUExecutionProvider`.

---

## Dev vs. Frozen Holdout Generalization (`N=50` Dev vs. `N=20` Untouched Holdout, frozen $\tau = -2.0$)

Evaluated `evals/holdout_set.jsonl` (14 under-represented postmortem/RFC queries + 6 unseen adversarial traps) under the frozen Dev threshold ($\tau = -2.0$) on CUDA GPU without re-calibration or prompt tuning:

| Dataset | Version | Recall@20 | MRR@5 | NDCG@5 | Refusal Acc | Trap Refusal | Faithfulness | Correctness | P95 Retrieval (ms) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Dev (`N=50`, CPU)** | `V0_NAIVE` | 0.70 | 0.47 | 0.46 | 0.68 | — | 0.44 | 0.48 | 143.6 |
| **Dev (`N=50`, CPU)** | `V4_FULL` | 0.84 (+0.14) | 0.62 (+0.14) | 0.60 (+0.14) | 0.78 | 1.00 | 0.69 | 0.70 | 1438.9 |
| **Holdout (`N=20`, CUDA)** | `V0_NAIVE` | 0.90 | 0.89 | 0.84 | 0.95 | 1.00 | 0.31 | 0.55 | 40.8 |
| **Holdout (`N=20`, CUDA)** | `V4_FULL` | 0.89 (-0.01) | 0.88 (-0.02) | 0.84 (-0.00) | 0.90 | **1.00** | **0.75** | **0.65** | **215.3** |

- **+44.2 pp Faithfulness Lift on Tied Retrieval:** On Holdout, `V0_NAIVE` (`0.9048` Recall@20) and `V4_FULL` (`0.8929` Recall@20) achieved virtually tied retrieval recall, yet `V4_FULL` lifted Faithfulness from **`0.3077` to `0.7500` (+44.23 pp)** and Correctness from `0.55` to `0.65`—empirically isolating Parent-Child Hydration + grounded prompting over fragmented child chunks.
- **100% Out-of-Sample Trap Refusal:** With $\tau = -2.0$ frozen, `V4_FULL` refused 6/6 unseen adversarial traps (`unanswerable_refusal_rate = 1.0`) with `1.0` citation validity.

---

## Cross-Family Blind Judge Audit (`N=20` Holdout Traces)

An independent reviewer model graded the 20 blind traces from `reports/holdout/ablation_report.json` (`V4_FULL`) via `incident-rag audit-judge` with the primary LLM judge (`openai/gpt-oss-120b`) verdicts and reasons hidden during labeling (`reports/human_audit.json`):

| Dimension | N | TP / TN / FP / FN | Agreement | TPR | TNR | Balanced Acc | Cohen's $\kappa$ |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Faithfulness** | 12 | 6 / 0 / 3 / 3 | 0.50 | 0.6667 | 0.0000 | 0.3333 | -0.3333 |
| **Correctness** | 20 | 13 / 6 / 0 / 1 | 0.95 | 0.9286 | 1.0000 | 0.9643 | 0.8864 |

- **Main Disagreement Modes (7 total mismatches):** Correctness alignment is high (`κ = 0.8864`, single disagreement on `hs_adv_04` phrasing nitpick). On Faithfulness (`N=12` non-refused answers), 3 judge false negatives stemmed from `max_context_tokens=4200` clipping deep parent sections before the judge inspected them (e.g., `hs_ei_04` `HttpOnly`) and strict phrasing checks (`hs_ei_02`, `hs_si_04`), while 3 judge false positives vacuously passed an empty generation (`hs_ei_03`, `""`) and missed inverted causal/blast-radius contradictions (`hs_rfc_02`, `hs_comp_03`).
- **Methodological Caveats:** Confidence threshold $\tau = -2.0$ was tuned in-sample on Dev (`golden_set.jsonl`); both online generator (`openai/gpt-oss-20b`) and automated judge (`openai/gpt-oss-120b`) share the same OpenAI OSS model family; and this blind audit pass was graded by an independent cross-family reviewer model via `audit-judge` with judge verdicts hidden rather than a separate human domain expert.

---

## Quickstart & Runbook

### 1. Environment Setup

Ensure Python 3.11+ is installed, then launch the local Qdrant vector database via Docker:

```bash
# Start local Qdrant container on localhost:6333
docker compose up -d

# Initialize local environment variables
cp .env.example .env

# Install package in editable development mode (or fastembed-gpu for CUDA)
pip install -e ".[dev]"
```

### 2. Corpus Ingestion

Parse Markdown postmortems and RFC documents from `data/corpus/manifest.jsonl`, extract contextual child chunks, and index into SQLite and Qdrant:

```bash
incident-rag ingest --device auto
```

### 3. Calibrate Confidence Gate

Analyze top-1 cross-encoder reranking score distributions between answerable and unanswerable benchmark queries:

```bash
incident-rag calibrate-gate --device cuda --rerank-model Xenova/ms-marco-MiniLM-L-6-v2
```

### 4. Run Ablation Ladder Benchmark

Execute deterministic Tier 1 evaluations across the V0–V4 ladder and export comparison tables and JSON failure diagnostics:

```bash
# Tier 1 IR metrics only (100% offline, zero LLM calls) with explicit device selection
incident-rag eval --tier1-only --device cuda --threshold -2.0

# Compare an alternative cross-encoder reranker on CUDA
incident-rag eval --tier1-only --device cuda --rerank-model BAAI/bge-reranker-base --threshold 0.952

# Full Two-Tier evaluation including Faithfulness & Correctness LLM-as-a-judge
incident-rag eval --tier2 --device auto

# Run blind interactive judge calibration on persisted Tier 2 traces
incident-rag audit-judge --report reports/holdout/ablation_report.json --version V4_FULL
```

Benchmark artifacts are written to `reports/ablation_diff.md` and `reports/ablation_report.json`.

### 5. Interactive Querying

Execute grounded incident queries with inline `[chunk_id]` citation verification and stage-latency tracing:

```bash
# Non-streaming grounded query (supports --device auto|cuda|cpu)
incident-rag query "What was the root cause of the Cloudflare 2022 BGP outage?" --device auto

# Real-time token streaming with time-to-first-token (TTFT) measurement
incident-rag query "Compare the 2022 Cloudflare incident with the 2021 Fastly CDN outage" --stream

# Run specific ablation ladder version (e.g. V0 baseline vs. V4 full)
incident-rag query "What does RFC 9113 specify for HTTP/2 GOAWAY frames?" --version V0_NAIVE
```

### 6. Run FastAPI Server

Start the lightweight FastAPI demo service providing REST and Server-Sent Events (SSE) endpoints:

```bash
uvicorn incident_rag.api.server:app --reload --port 8000
```

- **Health Check:** `GET http://localhost:8000/health`
- **JSON Query:** `POST http://localhost:8000/query` with body `{"query": "...", "version": "V4_FULL"}`
- **SSE Token Stream:** `POST http://localhost:8000/query/stream` yielding `event: token` frames and terminal `event: done` frame with `RAGResponse`.

---

## Project Structure

```text
.
├── AGENTS.md                       # Architectural standards and strict boundaries
├── pyproject.toml                  # Project metadata, dependencies, and CLI entrypoint
├── docker-compose.yml              # Local Qdrant container service
├── .env.example                    # Sample environment configuration
├── data/
│   ├── corpus/                     # Pre-downloaded postmortems & RFCs (read-only)
│   └── incident_rag.db             # Local SQLite parent chunk store
├── src/
│   └── incident_rag/
│       ├── config.py               # Pydantic Settings and V0-V4 ablation flag ladder
│       ├── core/
│       │   ├── exceptions.py       # Domain exception hierarchy
│       │   ├── protocols.py        # Abstract interfaces (Dependency Injection)
│       │   ├── schemas.py          # Strict Pydantic contracts and tracing schemas
│       │   └── tokens.py           # Exact tiktoken (cl100k_base) token counting & truncation
│       ├── storage/
│       │   ├── embedder.py         # Local FastEmbed ONNX dense embedding adapter
│       │   ├── providers.py        # Fail-loud ONNX CUDA/CPU provider resolver
│       │   ├── qdrant_store.py     # Qdrant client adapter (dense + sparse Modifier.IDF + RRF)
│       │   └── sqlite_store.py     # SQLite parent store with SHA-256 idempotency
│       ├── ingestion/
│       │   ├── chunker.py          # Parent-child chunker using tiktoken (cl100k_base)
│       │   ├── parsers.py          # Markdown postmortem and RFC text parsers
│       │   ├── pipeline.py         # Ingestion coordinator producing IngestionStats
│       │   └── tokenizer.py        # Stateless FastEmbed SparseTextEmbedding ("Qdrant/bm25") adapter
│       ├── retrieval/
│       │   ├── pipeline.py         # Async hybrid retriever, quota merger, edge ordering
│       │   ├── query_analyzer.py   # Deterministic metadata and comparative query planner
│       │   └── reranker.py         # Local ONNX cross-encoder and Confidence Gate
│       ├── generation/
│       │   ├── llm_client.py       # OpenAI-compatible AsyncOpenAI adapter
│       │   ├── pipeline.py         # Grounded generator, refusal short-circuit, tracer
│       │   ├── prompts.py          # Grounded citation prompts with tiktoken budget truncation
│       │   └── verifier.py         # Regex inline citation ID validator
│       ├── evals/
│       │   ├── dataset.py          # Stratified golden_set.jsonl loader and validator
│       │   ├── judge_calibration.py # Blind TPR, TNR, Balanced Accuracy & Cohen's kappa
│       │   ├── runner.py           # Ablation ladder runner and Markdown diff reporter
│       │   ├── tier1_metrics.py    # Recall@20, MRR@5, NDCG@5, Refusal, Latency metrics
│       │   └── tier2_judge.py      # Binary PASS/FAIL LLM-as-a-judge (Faithfulness/Correctness)
│       └── api/
│           ├── cli.py              # Typer CLI (ingest, query, eval, calibrate-gate, audit-judge)
│           ├── dependencies.py     # Composition root for component instantiation
│           └── server.py           # FastAPI sync and SSE streaming service
├── evals/
│   ├── golden_set.jsonl            # Corpus-grounded 50-query dev benchmark dataset
│   └── holdout_set.jsonl           # Untouched 20-query frozen holdout benchmark dataset
└── tests/                          # 100% offline unit tests (zero external network/Docker)
    ├── test_api.py
    ├── test_contracts.py
    ├── test_evals.py
    ├── test_generation.py
    ├── test_ingestion.py
    ├── test_parsers.py
    ├── test_retrieval.py
    └── test_tokenizer.py
```

---

## Testing & Quality Guarantees

All unit tests run completely offline using in-memory doubles and mocked protocols without requiring Docker, live network connections, or external API keys:

```bash
# Run complete test suite (74 offline unit tests)
pytest -v

# Run strict linting and style validation
ruff check src tests
```
