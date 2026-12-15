-- Persist shadow decision-model classifications (e.g. Jev) separately from
-- canonical document_analysis / argument_map rows until promotion gates pass.

CREATE TABLE IF NOT EXISTS shadow_decision_classifications (
    research_id             INTEGER NOT NULL,
    document_hash           TEXT    NOT NULL,
    analysis_version        TEXT    NOT NULL,
    run_id                  TEXT    NOT NULL,
    provider                TEXT    NOT NULL,
    model_version           TEXT    NOT NULL,
    question_set_version    TEXT    NOT NULL,
    document_key            TEXT    NULL,
    adapter_version         TEXT    NOT NULL,
    question_set_hash       TEXT    NULL,
    exclusion_rules_version TEXT    NOT NULL,
    unit_count              INTEGER NOT NULL DEFAULT 0,
    excluded_unit_count     INTEGER NOT NULL DEFAULT 0,
    incomplete_batch_count  INTEGER NOT NULL DEFAULT 0,
    permanent_error_count   INTEGER NOT NULL DEFAULT 0,
    total_latency_ms        DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    payload_json            TEXT    NOT NULL,
    created_at              TEXT    NOT NULL,
    PRIMARY KEY (
        research_id,
        document_hash,
        analysis_version,
        run_id,
        provider,
        model_version,
        question_set_version
    )
);

CREATE INDEX IF NOT EXISTS ix_shadow_decision_classifications_doc
    ON shadow_decision_classifications(research_id, document_hash);

CREATE INDEX IF NOT EXISTS ix_shadow_decision_classifications_model
    ON shadow_decision_classifications(provider, model_version, question_set_version);
