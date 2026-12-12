# Ablation Ladder Comparison Report

**Run Timestamp (UTC):** `2026-11-27T08:30:55.002059+00:00`  
**Total Benchmark Queries:** `50`

| Version | Recall@20 | MRR@5 | NDCG@5 | Refusal Acc | Faithfulness | Correctness | P95 Retrieval (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **V0_NAIVE** | 0.72 | 0.46 | 0.46 | 0.86 | N/A | N/A | 6.2 |
| **V1_HYBRID** | 0.86 (+0.14) | 0.63 (+0.17) | 0.59 (+0.13) | 0.86 | N/A | N/A | 12.8 |
| **V3_RERANK_GATE** | 0.86 (+0.14) | 0.59 (+0.13) | 0.54 (+0.08) | 0.96 | N/A | N/A | 104.4 |
| **V4_FULL** | 0.83 (+0.10) | 0.61 (+0.14) | 0.60 (+0.14) | 0.90 | N/A | N/A | 102.8 |
