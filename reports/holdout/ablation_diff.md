# Ablation Ladder Comparison Report

**Run Timestamp (UTC):** `2026-11-25T16:27:02.396576+00:00`  
**Total Benchmark Queries:** `20`

| Version | Recall@20 | MRR@5 | NDCG@5 | Refusal Acc | Faithfulness | Correctness | P95 Retrieval (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **V0_NAIVE** | 0.90 | 0.89 | 0.84 | 0.95 | 0.31 | 0.55 | 40.8 |
| **V4_FULL** | 0.89 (-0.01) | 0.88 (-0.02) | 0.84 (-0.00) | 0.90 | 0.75 | 0.65 | 215.3 |
