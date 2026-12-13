# Retrieval (canonical PostgreSQL full-text search)

Phase 1 removed `packages/research-store`. Canonical `research_search` and
`research_corpus_info` now query parser-owned `research_retrieval_chunks`
joined to `parsed_research` in the consolidated Nexus PostgreSQL instance via
`services/tools/postgres_retrieval_adapter.py`.

| Artifact | Location | Notes |
| --- | --- | --- |
| Canonical Postgres adapter | `src/research_analysis_layer/services/tools/postgres_retrieval_adapter.py` | Full-text search (`websearch_to_tsquery` + `ts_rank_cd`) with `ILIKE` fallback and `AsOfScope` enforcement |
| GIN FTS index migration | `migrations/007_retrieval_chunks_fts_index.sql` | Expression index on `to_tsvector('english', coalesce(title, '') || ' ' || text)` |
| Corpus tool schema | `packages/research_analyst/schemas/corpus_tool_schema.json` | Loaded by `ToolRegistry` for `research_search` / `research_corpus_info` |
| Judged eval queries | `packages/research_analyst/evals/retrieval/queries.jsonl` | Three-query set from research-store |
| Hybrid ranking reference | `preserved/hybrid_search.py`, `preserved/keywords.py` | **Not imported** — reference copy if semantic embeddings are added later |

`register_agent_tools()` selects Tholos when `RESEARCH_ANALYST_THOLOS_ENABLED=true`,
PostgreSQL retrieval whenever `RESEARCH_ANALYST_PARSED_DATABASE_URL` /
`NEXUS_DATABASE_URL` is configured, and falls back to the retired `DistillAdapter`
only when neither is set.
