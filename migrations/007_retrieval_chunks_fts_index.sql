-- Add GIN full-text search index over parser-owned research_retrieval_chunks
-- to accelerate canonical PostgreSQL research_search queries from research_analyst.

CREATE INDEX IF NOT EXISTS idx_research_retrieval_chunks_fts
    ON research_retrieval_chunks
    USING GIN (to_tsvector('english', coalesce(title, '') || ' ' || text));
