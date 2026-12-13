-- Allow stale_running incidents emitted by research_pipeline_ops.monitor.
-- Idempotent: matches live Mac mini database state and ensures fresh databases
-- accept stale_running rows alongside failed/degraded/stalled/overdue/spool_backlog/control_plane_unavailable.

ALTER TABLE pipeline_ops.incidents
    DROP CONSTRAINT IF EXISTS chk_pipeline_ops_incident_kind;

ALTER TABLE pipeline_ops.incidents
    ADD CONSTRAINT chk_pipeline_ops_incident_kind
    CHECK (kind IN (
        'failed',
        'degraded',
        'stalled',
        'overdue',
        'spool_backlog',
        'control_plane_unavailable',
        'stale_running'
    ));
