# Architecture Review Findings — Gemini 4 Neon (Nov 28, 2026)

**Status:** for Nate's review. Nothing in this doc has been acted on yet.
**Reviewed:** `main` at `c46aec3` (PR #76 merge). Model `gemini-4-neon`, default thinking. Context pack of about 393k tokens: goals/design docs, migrations, configs, and key production source. Tests, evals, fixtures, prompt bodies, and secrets were excluded.
**Verification:** Build-a-Bot checked each critical recommendation against the repo at `c46aec3`.

## Verification summary

| # | Recommendation | Verdict | Effort |
|---|---|---|---|
| 1 | Add `stale_running` to the `pipeline_ops` incidents check constraint (`monitor.py` vs `migrations/005_pipeline_ops_control_plane.sql`) | Confirmed | 1–2 h |
| 2 | Analyst Postgres compat: `RETURNING id` on tables with no `id`, SQLite-only `group_concat`, sqlite Docker `HEALTHCHECK`, forecast upload writes columns missing from `economic_event_forecasts` | Confirmed; the forecast mismatch is worse than Neon saw: UndefinedColumn rather than an unhandled UniqueViolation | 1–2 days |
| 3 | Dispatcher selects `consensus`/`importance_indicator`, which `economic_events` lacks; `fromisoformat()` on psycopg `date`; once fixed, Morning Attention would pad calendar events into points, which breaks the "zero claims = silent" rule | Confirmed | ~0.5 day |
| 4 | PDF synthesis aborts when `themes` is empty; dict-shaped `street_agrees_splits` dropped | Partly: the abort and the dropped signal are real, but analysis payloads may still carry model-emitted themes, so "every re-derived run is empty" is overstated | 2–3 days |
| 5 | Relay→parser intake: parser unlinks relay handoff PDF, raw RFC 2822 date vs `fromisoformat()`, only the primary PDF is processed, failed handoff never retried, non-atomic `manifest.json` | Confirmed | 1–2 days |
| 6 | One bad spooled ops event blocks the queue (`flush()` breaks on first exception, no dead-letter) | Confirmed | ~1 day |
| 7 | Manual reprocess/backfill runs advance the cron watermark (`run_type` is not filtered) | Confirmed | ~2 h |
| 8 | Finish the Mac mini cutover before retiring Supabase | Likely stale: it's based on September docs and seed data, but the mini has run the pipeline_ops jobs since early Nov 2026. The real fix is updating the docs | docs |

Neon's non-critical notes, which were not re-audited, are at the end of the review below.

**Suggested order:** 1, 7, 3, then 6, 5, 2, then 4.

---

## Full Neon review (verbatim)

## (A) Restated Goals

### What Nexus is for

Nexus is a pre-production, multi-package financial research processing pipeline targeting a single Mac mini host, structured around one canonical workflow (`docs/2026-09-20-suite-rationalization-plan.md`, `docs/phase-0-decisions-and-inventory.md`, `docs/2026-10-20-centralized-batch-operations-plan.md`):

```text
research_gleaner (human highlights: Notion / reMarkable)  [capture & query]
research-relay (privacy-scrubbed Gmail/Proton transport)  [optional intake]
  -> research_parser (Drive / relay PDF -> canonical source, spans, retrieval chunks)
  -> research_analyst (argument_map claims, consensus/graph queries, forecasts)
  -> research_dispatcher (cross-document PDF briefs + Morning Attention Proey handoff)
```

Supported by `packages/research_pipeline_ops` as a shared, metadata-only operational run journal, incident queue, and allowlisted retry control plane.

Core locked goals and architectural invariants:

1. **One canonical research database (local PostgreSQL), no Supabase.** Exit Supabase completely to eliminate hosted cost and coupling. Local PostgreSQL (`nexus-postgres` via root `docker-compose.yml`) owns durable source documents, spans, retrieval chunks, analyst semantic records (`argument_map`, consensus/shift state, forecasts), dispatch history, and operational run/incident metadata. SQLite is reserved for package-local operational state (parser polling state, relay ledgers, gleaner capture store, analyst evals/golden sets, and ops spools). Migration is via **re-derive** (clear parser watermark, re-parse Drive PDFs, re-run analyst), not backfill or dual-write.
2. **One canonical semantic claims store.** Analyst-owned `document_analysis` (`argument_map` with `claim_key` / `referent_key`) is the single source of truth for claims. Consensus, divergence, argument-graph queries, street-agrees, and Morning Attention claim notes are all derived from `argument_map`. Parser migration 004’s `research_claims` / entities / relations tables are dropped; Notion LIBRARY body extraction is demoted and forbidden as a live Morning Attention claim source.
3. **Strict package boundaries and small-package ownership.** The repo root is not an application; each package keeps its own install/run/test commands (`AGENTS.md`, `README.md`). Two packages (`morning_research` and `research-store`) were pruned from Nexus.
4. **Hard privacy boundary at `research-relay`.** Reconstruct clean messages without original RFC822 forwarding, strip transport/threading headers, redact private addresses, strip quoted history, enforce attachment policy, and fail-closed on document-metadata scrubbing (R1) before SMTP delivery, Drive archiving, or parser intake handoff (R2/R3). Downstream packages must never see raw private email or unsanitized attachments.
5. **Centralized, metadata-only batch operations control plane.** Track scheduled job runs, heartbeats, overdue/stalled/failed/degraded/orphan conditions, leaseable incidents, and auditable allowlisted retries (`launchctl kickstart -k` only, `shell=False`) in `pipeline_ops.*`, with local SQLite spooling so PostgreSQL outages never break domain jobs and no research/email/highlight content or secrets enter `pipeline_ops`.
6. **Protected analytical core and eval surface.** Preserve parser extraction logic, analyst reasoning/prompts/Slice 2–3 consensus and eval tooling (`ArgumentJudge`, linters, rubric gates), publisher-only positions (never thesis/contrarian lenses), and config-driven calibration knobs.

### What Nexus is not for

- Not a unified monolithic Python distribution or web app/dashboard.
- Not a hosted production SaaS with external consumers, SLAs, dual-write/parity windows, or Supabase Edge Functions / hosted document viewer (all retired).
- Not a second research store inside `research_pipeline_ops`, nor a replacement for package-owned idempotency ledgers.
- Not an arbitrary command runner, auto-delivery retrier, or in-Nexus Dexter caller (Morning Attention emits local handoff files for Proey and `awaiting` pointers for external Dexter; it never invents live numbers or sends SMTP pings for Morning Attention).
- Not a home for verbatim copyrighted source texts or human gold argument annotations (those live in a separate private `RESEARCH_ANALYST_GOLD_DIR` repo).

### Authoritative resolution of doc contradictions

Several package READMEs/CLAUDE docs lag behind locked `docs/` decisions and shipped code:

- **Supabase vs. local PostgreSQL:** `packages/research_parser/{README.md, CLAUDE.md}`, `packages/research_dispatcher/{README.md, CLAUDE.md}`, and `packages/research_analyst/{README.md, docs/round_pipeline.md}` still describe Supabase writes/reads, parser-mode dispatch, `mark_as_synthesized()`, and feedback Edge Functions. The code has already removed `supabase-py`, retired `packages/research_dispatcher/supabase/` and parser mode, and moved parser/analyst/dispatcher to `psycopg` against local PostgreSQL. The `2026-09-20` / `2026-09-21` plans are authoritative.
- **Cross-pipeline operations telemetry (Decision 6 reversed):** `docs/phase-0-decisions-and-inventory.md` (2026-09-21) originally rejected shared telemetry. `docs/2026-10-20-centralized-batch-operations-plan.md` superseded that decision by creating in-repo `packages/research_pipeline_ops` + `migrations/005_pipeline_ops_control_plane.sql`, and all five producer packages now import and emit to it. The `2026-10-20` plan is authoritative.
- **Morning digest / LIBRARY claims:** `morning_research` is killed (removed from Nexus), and `docs/morning-attention-ops.md` (2026-10-06 lock) makes analyst `argument_map` the sole claim source for Morning Attention, superseding Notion LIBRARY extraction.

---

## (B) Architecture Assessment

### End-to-end pipeline walk

1. **Glean / capture (`packages/research_gleaner`):** Cleanest boundary in the repo. Captures Notion colored text and reMarkable native PDF `GlyphRange` highlights into a local SQLite+FTS5 store (`gleaner.db`) and atomic timestamped JSON batches. Correctly separates immutable `source_style` from mutable routing `intent`, enforces per-source `fcntl` overlap locks, and publishes sanitized counts to `pipeline_ops` (`gleaner.notion`, `gleaner.remarkable`). Intentionally decoupled from downstream intake for slice 1 (agents query via `research-gleaner query`).
2. **Relay & intake handoff (`packages/research-relay`):** Strong conceptual separation of concerns: `run` handles Gmail/Proton IMAP → reconstruction → Proton SMTP + loop controls (identity stamp, daily caps, circuit breaker) and only enqueues Proton-native archive rows; `archive` runs on a separate lock (`archive.lock`) to upload PDFs/Docs to Drive and optionally write R2/R3 intake bundles (`manifest.json` + PDFs) under `intake.handoff_dir`. However, the R2/R3 handoff edge has concrete durability and contract bugs (piggybacked after archive completion without retry tracking, redundant IMAP re-fetch, and raw RFC 2822 dates that parser cannot parse).
3. **Parser (`packages/research_parser`):** Cleanly refactored to parse-and-store only (`Docling` digital → optional OCR retry → optional `MinerU` → deterministic boilerplate strip → `PostgresSourceStore` transaction writing `parsed_research`, `research_document_artifacts`, `research_spans`, `research_retrieval_chunks`). `supabase-py` is gone and parser migration 004’s claims tables are excluded from `migrations/001_parser_schema.sql`. However, the relay intake adapter in `pipeline.py` has a severe defect: `_process_file_once` unlinks `local_pdf_path` in `finally:`, destroying the relay bundle’s PDF on the first attempt (breaking retries and re-runs), drops non-primary PDF attachments, and loses relay provenance on artifact resume.
4. **Analyst (`packages/research_analyst`):** Reads parser `state.db` (SQLite) for incremental selection, hydrates from PostgreSQL (`PostgresParsedDbClient`), runs deterministic chunk/assertion/world-graph passes plus multi-round LLM debate/synthesis (`RoundExecutor`) producing `document_analysis` (`argument_map`), runs consensus/argument-graph/shift queries, stages/uploads forecasts, and exports JSON `DispatchBatch` files.
   - **Major architectural shortcut:** Rather than splitting the ~110 KB `AnalysisStore` god class into domain repositories as planned in Phase 3, the implementation wrapped `psycopg` in a regex SQLite-compatibility shim (`postgres_compat.py`) and copied SQLite DDL into `migrations/002_analyst_schema.sql`. That shim has **active PostgreSQL runtime crashes** (`RETURNING id` appended to three tables with no `id` column; SQLite-only `group_concat()` in `get_forecast_extraction_sources()`).
   - **Watermark coupling:** Manual `reprocess` and `backfill` runs write `selected_watermark` into `analysis_runs`, which `get_latest_successful_watermark()` reads without filtering by `run_type = 'cron'`, allowing manual jobs to corrupt incremental cron progress.
   - **Docker healthcheck mismatch:** `Dockerfile` healthcheck still probes a local SQLite file even when PostgreSQL is configured via `NEXUS_DATABASE_URL`.
5. **Dispatcher (`packages/research_dispatcher`):** Successfully pruned Supabase, parser mode, and retired Edge Functions/Storage. Now has two paths:
   - **PDF report (`src/main.py`):** Loads analyst `DispatchBatch` JSON, queries local PostgreSQL calendar tables (`economic_events`, `supply_events`), runs multi-stage LLM synthesis, renders PDF, emails via SMTP, and records history in local SQLite (`dispatch_history.db`) + JSON (`synthesis_history.json`). **Two severe breakages block local-PostgreSQL end-to-end runs:** (a) `database.py` selects `consensus, importance_indicator` columns that do not exist in `migrations/002_analyst_schema.sql` and `formatter.py` assumes string dates instead of `psycopg` `datetime.date` objects; (b) `Synthesizer.synthesize()` aborts when `input_data["themes"]` is empty—which is the normal state on a freshly re-derived parse-only corpus because parser no longer writes `research_themes`.
   - **Morning Attention (`src/claim_notes/run_morning_attention.py`):** Clean deterministic projection from analyst `argument_map` → `claim-note-v1` (with Gerhard validators, Dexter `awaiting` pointers, and Proey handoff files) plus `pipeline_ops` run reporting (`dispatcher.morning_attention_handoff`). One subtle invariant bug: once `economic_events` stops crashing, `build_morning_attention()` will pad an empty-claims day with calendar events, breaking the locked "zero claims = silent" contract.
6. **Shared Ops Control Plane (`packages/research_pipeline_ops`):** Well-structured overall—dependency direction is strictly one-way (producers depend on `research_pipeline_ops`, never vice versa), payloads are sanitized, retry execution uses an allowlisted `launchd_label` from `pipeline_ops.jobs` with `shell=False`, and claims use `FOR UPDATE SKIP LOCKED` with expiring leases. **Two production-blocking bugs remain:** (a) `monitor.py` emits incident kind `'stale_running'`, which violates `chk_pipeline_ops_incident_kind` in `migrations/005_pipeline_ops_control_plane.sql` and crashes `nexus-ops check`; (b) `PipelineOpsClient.flush()` breaks on the first error with no dead-letter path, so one permanently invalid spooled event permanently blocks all future telemetry for that producer.

### Assessment of key architectural dimensions

- **Package boundaries & field ownership:** Mostly respected (`document_id` / spans owned by parser; `argument_map` / `claim_key` / `referent_key` / `document_key` owned by analyst; delivery ledgers owned by relay/dispatcher). The one notable boundary leak is `research_analyst` directly opening `research_parser/data/state.db` over the filesystem (`StateDbReader`), which ties both packages to a shared host/volume even though `parsed_research` already lives in shared PostgreSQL.
- **PostgreSQL vs. SQLite split:** Substantially advanced toward the locked goal, but incomplete in two ways: (1) `AnalysisStore` on PostgreSQL has broken SQL translations (blocking Phase 3/5), and (2) `research_dispatcher`’s `DispatchStore` (`dispatch_history.db`) and `SynthesisDeltaTracker` (`synthesis_history.json`) remain local SQLite/JSON rather than PostgreSQL.
- **Alignment with locked `docs/` decisions:** Code matches the Phase 1–4 pruning/porting decisions and the `2026-10-20` control-plane design well, **except** for the unfinished `AnalysisStore` repository split, the unactivated `pipeline_ops.jobs` catalog, and the deferred Mac mini production repointing from legacy `research_processing/` checkouts.

---

## (C) Critical Recommendations

### 1. Add `'stale_running'` to `pipeline_ops.incidents` check constraint
- **Change:** Add a forward migration (`migrations/006_pipeline_ops_stale_running_kind.sql`) dropping and recreating `chk_pipeline_ops_incident_kind` on `pipeline_ops.incidents` to include `'stale_running'`, and update `migrations/README.md`. Add an integration test in `research_pipeline_ops` running `check()` against a stale orphan row.
- **Evidence:**
  - `migrations/005_pipeline_ops_control_plane.sql` (`chk_pipeline_ops_incident_kind` allows only `'failed'`, `'degraded'`, `'stalled'`, `'overdue'`, `'spool_backlog'`, `'control_plane_unavailable'`).
  - `packages/research_pipeline_ops/src/research_pipeline_ops/monitor.py` (`stale_running_condition()` creates `kind="stale_running"` and `check()` upserts it into `pipeline_ops.incidents`).
- **Risk if ignored:** The first time any enabled job leaves a crashed `running` row past its stale threshold, `nexus-ops check` fails with a PostgreSQL `CheckViolation`, rolling back the entire transaction and breaking incident detection/resolution across all Nexus jobs.
- **Rough effort & owner:** 1–2 hours; owned by root `migrations/` and `packages/research_pipeline_ops`.

### 2. Fix PostgreSQL runtime crashes and Docker healthcheck in `research_analyst`
- **Change:**
  1. In `packages/research_analyst/src/research_analysis_layer/db/postgres_compat.py`, stop appending `RETURNING id` to tables that have no `id` column—at minimum add `"shadow_document_analysis": None`, `"consensus_cluster_state": None`, and `"shadow_street_digest": None` to `_INSERT_RETURNING_COLUMN` (prefer an explicit allowlist of tables whose callers actually read `cursor.lastrowid`, such as `analysis_runs` and `analysis_reviews`).
  2. In `packages/research_analyst/src/research_analysis_layer/db/analysis_store.py`, replace SQLite-only `group_concat(e.text, ' ')` in `get_forecast_extraction_sources()` with PostgreSQL `string_agg(e.text, ' ')` when `self._backend == "postgres"`.
  3. In `packages/research_analyst/Dockerfile`, update `HEALTHCHECK` to check PostgreSQL connectivity (`psycopg.connect`) when `RESEARCH_ANALYST_ANALYSIS_DB_URL` / `NEXUS_DATABASE_URL` is a `postgresql://` URL, falling back to SQLite only when using SQLite.
  4. Verify `ForecastMatcher.to_upload_payload()` (omitted from pack: `packages/research_analyst/src/research_analysis_layer/services/forecast_matcher.py`) against `economic_event_forecasts` in `migrations/002_analyst_schema.sql` (`id, research_id, payload, created_at`) and handle `psycopg.errors.UniqueViolation` alongside `HTTPError(409)` in `main.py:_upload_forecasts_report()`.
- **Evidence:**
  - `migrations/002_analyst_schema.sql` (`shadow_document_analysis`, `consensus_cluster_state`, `shadow_street_digest` have composite/text PKs and no `id` column).
  - `packages/research_analyst/src/research_analysis_layer/db/postgres_compat.py` (`_INSERT_RETURNING_COLUMN` only exempts `analysis_documents`; `adapt_sql()` does not translate `group_concat`).
  - `packages/research_analyst/src/research_analysis_layer/db/analysis_store.py` (`get_forecast_extraction_sources()`, `write_shadow_document_analysis()`, `replace_consensus_cluster_state()`, `write_shadow_street_digest()`).
  - `packages/research_analyst/src/research_analysis_layer/hourly_tick.py` (invokes `sync-forecasts` on every hourly tick).
  - `packages/research_analyst/Dockerfile` (`HEALTHCHECK` uses `sqlite3` unconditionally).
- **Risk if ignored:** On local PostgreSQL, every hourly analyst tick fails/degrades in `sync-forecasts`; consensus-shift tracking, shadow street digest, and shadow debate all crash with `UndefinedColumn`; and Docker marks the hourly analyst container unhealthy.
- **Rough effort & owner:** 1–2 days (including a PostgreSQL integration test covering every `AnalysisStore` method); owned by `packages/research_analyst`.

### 3. Fix local-PostgreSQL calendar schema/type breakages and Morning Attention empty-day silence in `research_dispatcher`
- **Change:**
  1. Add a forward migration adding `consensus TEXT` and `importance_indicator TEXT` to `economic_events` (matching `packages/research_dispatcher/src/database.py`), or update `DatabaseClient.query_economic_events()` to match the canonical columns.
  2. In `packages/research_dispatcher/src/formatter.py`, update `format_economic_calendar()` and `format_supply_calendar()` to handle `datetime.date` / `datetime.datetime` objects returned by `psycopg` (not just ISO strings).
  3. In `packages/research_dispatcher/src/claim_notes/products/morning_attention.py`, return an empty `points` list when `ranked_notes` is empty so calendar events cannot make a zero-claims day non-silent.
- **Evidence:**
  - `migrations/002_analyst_schema.sql` (`economic_events` lacks `consensus` and `importance_indicator`).
  - `packages/research_dispatcher/src/database.py` (`query_economic_events()` queries both missing columns with no fallback).
  - `packages/research_dispatcher/src/main.py` (calls `query_economic_events()` unconditionally before report formatting).
  - `packages/research_dispatcher/src/formatter.py` (`datetime.fromisoformat(event_date)` fails on `datetime.date`).
  - `packages/research_dispatcher/src/claim_notes/products/morning_attention.py`, `ops.py`, and `docs/morning-attention-ops.md` ("Zero projected claims → silent").
- **Risk if ignored:** `research_dispatcher/src/main.py` crashes on every run against the consolidated local PostgreSQL schema (`UndefinedColumn` then `TypeError`), and once calendar reads work, Morning Attention breaks its locked silent-on-empty-claims contract by pushing calendar-only notebooks and Grok Bot pings.
- **Rough effort & owner:** 0.5 day; owned by `packages/research_dispatcher` + root `migrations/`.

### 4. Decouple `research_dispatcher` PDF synthesis from retired `research_themes`
- **Change:** In `packages/research_dispatcher/src/synthesizer.py` and `src/throughline_input_builder.py`, stop aborting synthesis when `input_data["themes"]` is empty if analyst-owned fields (`assertions`, `trades`, `trading_opportunities`, `world_edges`, `forecasts`, or `cross_document_signals["street_agrees_splits"]`) are present; include those analyst-owned signals in `_prepare_stage1_payload()`; and handle dict-shaped `street_agrees_splits` instead of dropping non-list values in `_build_signal_clusters()`. (First confirm in omitted `packages/research_analyst/src/research_analysis_layer/services/dispatch_batch_exporter.py` and `round_executor.py` whether pseudo-themes are synthesized; even if partially populated, `street_agrees_splits` is currently dropped.)
- **Evidence:**
  - `packages/research_parser/src/storage/postgres_store.py` (never writes `research_themes`).
  - `packages/research_analyst/src/research_analysis_layer/models/document_models.py` ("Parser no longer writes themes") and `models/agent_inputs.py` ("`themes[]` is an optional extraction overlay and is often empty").
  - `packages/research_dispatcher/src/synthesizer.py` (`if not input_data["themes"]: return None`; `_prepare_stage1_payload()` drops everything except `themes`, `trades`, `cross_document_clusters`; `_build_signal_clusters()` skips non-list entries).
- **Risk if ignored:** After re-deriving the corpus on local PostgreSQL (where `research_themes` has zero rows), `research_dispatcher/src/main.py` silently skips synthesis on every run and delivers empty reports, failing the Phase 5 end-to-end gate.
- **Rough effort & owner:** 2–3 days; owned by `packages/research_dispatcher`.

### 5. Fix destructive PDF unlinking, date loss, and unretried handoffs on the `research-relay -> research_parser` intake edge
- **Change:**
  1. In `packages/research_parser/src/pipeline.py`:
     - Only unlink `file_path` in `_process_file_once`’s `finally:` block when `local_pdf_path is None` (never delete relay handoff PDFs).
     - Pass `relay_artifact` into `_load_resumable_source()` so storage retries rebuild via `build_source_document_from_relay()` instead of overwriting `relay://` URI and `relay_key` with `gdrive://`.
     - Process all PDF attachments in `RelayIntakeArtifact.attachments` (not only `primary_pdf_path()`), matching each attachment’s filename against `archive_pdf_drive_ids`.
  2. In `packages/research-relay/src/research_relay/{archive_job.py, intake_handoff.py, ledger.py}`:
     - Pass ISO-8601 `original_date` (reusing `_original_date_iso()` from `intake_contract.py`) instead of the raw RFC 2822 `Date` header so parser’s `RelayIntakeArtifact.source_date()` parses it.
     - Reuse the already-reconstructed message/payloads from `_process_row()` instead of re-fetching via IMAP inside `_maybe_write_intake_handoff()`, and write `manifest.json` atomically via temp-file rename.
     - Factor `intake_written_at` into `Ledger.archive_is_complete()` / `list_incomplete()` when `cfg.intake.enabled` is true so a transient error writing the handoff bundle is retried on the next archive pass.
- **Evidence:**
  - `packages/research_parser/src/pipeline.py` (`_process_file_once` sets `file_path = local_pdf_path` and unlinks it unconditionally in `finally:`; `_load_resumable_source` calls `build_source_document`; `process_relay_intake` only handles `primary_pdf_path()`).
  - `packages/research_parser/src/intake/relay_contract.py` (`source_date()` uses `datetime.fromisoformat()`).
  - `packages/research-relay/src/research_relay/archive_job.py` (`original_date = str(original.get("Date") or "").strip() or None`; redundant `imap.fetch_by_message_id` after archive completion).
  - `packages/research-relay/src/research_relay/ledger.py` (`archive_is_complete()` ignores `intake_written_at`).
  - `packages/research-relay/src/research_relay/intake_handoff.py` (non-atomic `manifest.json` write).
- **Risk if ignored:** Any transient parse or Postgres failure on attempt 1 permanently deletes the relay handoff PDF and loses the document; multi-PDF emails silently drop attachments; every relay-ingested document loses its original publication date; and a transient error writing the handoff bundle permanently strands the message with no retry.
- **Rough effort & owner:** 1–2 days; split across `packages/research_parser` and `packages/research-relay`.

### 6. Prevent head-of-line poison-pill deadlock in `PipelineOpsClient` SQLite spool
- **Change:** In `packages/research_pipeline_ops/src/research_pipeline_ops/client.py`, classify `flush()` errors into transient transport errors (stop and retry later) versus permanent SQL/data/state errors (e.g., `psycopg.errors.DataError`, `IntegrityError`, missing-run `PipelineOpsError`), dead-lettering permanent failures after a bounded retry count (e.g., 3 attempts) into a separate SQLite table or status so subsequent healthy events can still drain. Surface dead-letter/backlog status so `spool_backlog` can be observed.
- **Evidence:**
  - `packages/research_pipeline_ops/src/research_pipeline_ops/client.py` (`_submit()` diverts all events to SQLite whenever `spool_depth() > 0`; `flush()` catches all `Exception` and immediately `break`s without ever skipping a permanently failing row).
  - `docs/2026-10-20-centralized-batch-operations-plan.md` (requires resilient replay and `spool_backlog` visibility).
- **Risk if ignored:** One permanently unreplayable event in a producer’s spool wedges telemetry for that package indefinitely; `nexus-ops check` then treats a healthy job as permanently `overdue` and triggers false incidents/kickstarts while the spool silently fills to `spool_max_rows`.
- **Rough effort & owner:** 1 day; owned by `packages/research_pipeline_ops`.

### 7. Isolate `research_analyst` incremental cron watermarks from manual `reprocess` and `backfill` runs
- **Change:** In `packages/research_analyst/src/research_analysis_layer/db/analysis_store.py`, filter `get_latest_successful_watermark()` with `AND run_type = 'cron'` (and avoid recording `selected_watermark` on `manual_reprocess` / `manual_backfill` runs in `pipelines/run_batch.py`).
- **Evidence:**
  - `packages/research_analyst/src/research_analysis_layer/db/analysis_store.py` (`get_latest_successful_watermark()` queries all `run_type` values).
  - `packages/research_analyst/src/research_analysis_layer/pipelines/run_batch.py` (`reprocess()` and `backfill()` both write `selected_watermark` via `_run_from_state_rows()`).
- **Risk if ignored:** Reprocessing an older `--file-id` rewinds the incremental watermark (causing hourly runs to re-scan old rows and potentially starve new documents), while a backfill or `--research-id` reprocess can advance the watermark past unanalyzed parser documents and silently skip them.
- **Rough effort & owner:** 2 hours; owned by `packages/research_analyst`.

### 8. Execute Mac mini checkout reconciliation and controlled cutover before retiring Supabase
- **Change:** Complete the deferred Phase 0/Phase 1 ops cutover on the Mac mini: diff and repoint `research_parser`, `research_analyst`, and `research_dispatcher` from legacy `research_processing/` to Nexus (updating cron vars from deprecated unprefixed `MODE` / `USE_SKILL_PIPELINE` to `RESEARCH_DISPATCHER_*`), decommission the live `morning_research` cron and `research-store-indexer-1` container (`docs/phase-1-ops-checklist.md`), run one full local-PostgreSQL `parse -> analyze -> dispatch` verification after applying fixes #1–#7, and enable `pipeline_ops.jobs` rows one by one after producer canaries.
- **Evidence:**
  - `docs/2026-09-20-suite-rationalization-plan.md` ("Every production service except relay runs from the legacy `/Users/ncdial/devwork/research_processing/` checkout... Changes made in this monorepo do not reach production").
  - `docs/phase-0-decisions-and-inventory.md` (Mac mini repointing deferred).
  - `migrations/005_pipeline_ops_control_plane.sql` (all 8 catalog jobs seeded `enabled = FALSE`).
- **Risk if ignored:** None of the Nexus local-PostgreSQL, Slice 2/3 analyst, or `pipeline_ops` work takes effect in production, while legacy jobs continue mutating Supabase and diverging from Nexus `main`.
- **Rough effort & owner:** 1–2 days (operator-led on Mac mini, spanning deployment configs across packages).

---

## (D) Non-Critical Observations

- **Stale documentation across packages:** `packages/research_parser/{README.md, CLAUDE.md, docs/README.md, docs/reviewing-state-database.md}`, `packages/research_dispatcher/{README.md, CLAUDE.md, src/main.py}`, and `packages/research_analyst/{README.md, AGENTS.md, docs/round_pipeline.md}` still describe Supabase, parser mode, `mark_as_synthesized()`, Edge Functions, and `research_processing/` paths. Root `AGENTS.md` omits `packages/research_pipeline_ops`.
- **Incomplete `AnalysisStore` split and protocol drift:** `AnalysisStore` remains a ~110 KB monolith rather than domain-split repositories. `packages/research_analyst/src/research_analysis_layer/db/store_protocol.py` has signature drift vs. `AnalysisStore` (`replace_document_analysis` omits `parser_updated_at`; `list_consensus_cluster_state` / `replace_consensus_cluster_state` annotate `list[ClusterState]` instead of `dict[str, ClusterState]`).
- **Dead legacy code and schemas left in tree:** `packages/research_parser/src/research_memory/persist.py` (unused Supabase-style `.table()` calls), `packages/research_analyst/src/research_analysis_layer/db/{parsed_db_client,calendar_db_client}.py` (unused PostgREST HTTP methods on base classes), legacy per-package SQL migrations (including parser migration 004’s dropped claims tables), and dropped legacy tables (`trading_analysis`, `short_time_horizon_analysis`, `talking_points_analysis`) still created in `migrations/002_analyst_schema.sql`.
- **Remaining SQLite/JSON vs. PostgreSQL drift:** `research_dispatcher` still stores dispatch history in local SQLite (`state/dispatch_history.db`) and synthesis deltas in `state/synthesis_history.json` rather than PostgreSQL. `research_analyst` still couples directly to `research_parser`'s local SQLite `state.db` (`StateDbReader`), limiting multi-host deployment. `research_analyst/config.py` unconditionally overrides any `sqlite://` `ANALYSIS_DB_URL` whenever `NEXUS_DATABASE_URL` is set, preventing explicit local-SQLite overrides when root `.env` is populated.
- **Minor `pipeline_ops` / packaging gaps:**
  - `migrations/003_pipeline_ops_schema.sql` view `v_document_progress` still references retired `store.complete` and unemitted `dispatcher.complete`, so `current_blocking_stage` stalls at `store.complete`.
  - `packages/research-relay/src/research_relay/cli.py` maps process-level operational failures (`circuit_open`, `circuit_tripped`, `operational_failures`) to ops status `"degraded"` (warning) instead of `"failed"` (error).
  - `packages/research_dispatcher` has no `pyproject.toml` (only `requirements.txt`), despite `run_morning_attention.py` importing `research_pipeline_ops` at module load.
  - `packages/research_dispatcher/src/claim_notes/ops.py` still calls `NotionLibraryDigestReader` over HTTP if `RESEARCH_DISPATCHER_NOTION_TOKEN` is set, even though LIBRARY is demoted to diagnostics-only (a Notion outage could fail Morning Attention).
  - `packages/research_analyst/src/research_analysis_layer/main.py` creates `latest.json` as a relative symlink to `output_path.name` inside `batch_out_dir`, which becomes a dangling link if `--out` points elsewhere.
  - Database roles in `migrations/005_pipeline_ops_control_plane.sql` are not yet separated into least-privilege producer vs. monitor roles (noted as an open check in the batch-ops plan).
- **No active root CI:** Only `packages/research_analyst/.github/workflows/` exists (ignored by GitHub Actions in a subdirectory); there is no root `.github/workflows/`.

---

## (E) Confidence and Gaps

Overall confidence in the critical findings above is **high** because every recommendation in Section C is backed by direct code and SQL schema inspection in this pack. Confidence in **omitted subsystems** is constrained by the following gaps:

1. **Relay privacy/sanitization internals omitted** (`packages/research-relay/src/research_relay/{metadata_scrub,reconstruct,redact,quotes,attachments,body_pdf,drive_archive,gmail_imap,proton_imap,proton_smtp,oauth,keychain,logging_setup}.py`):
   - *Limitation:* Cannot verify that R1 fail-closed PDF/image/OOXML metadata scrubbing, header stripping, private-address redaction, or log redaction are free of bypasses or leaks. Because the suite rationalization plan called R1 the highest-severity privacy item, those modules and their tests should be audited directly before relying on the privacy claim.
2. **Analyst domain services and tool adapters omitted** (`packages/research_analyst/src/research_analysis_layer/services/*.py`, `services/tools/*.py`):
   - *Limitation:* Cannot inspect `round_executor.py`, `dispatch_batch_exporter.py`, `forecast_matcher.py`, `argument_graph.py`, `consensus_cluster.py`, `consensus_shift.py`, `backfill.py`, `hydrator.py`, `selector.py`, `distill_adapter.py`, or `registry.py`. This leaves three specific unknowns:
     - Whether `round_executor.py` / `dispatch_batch_exporter.py` synthesizes pseudo-themes into `DocumentAnalysis.themes` (affecting the exact trigger of Recommendation 4) or still reaches into `store._connect()`.
     - Whether `ForecastMatcher.to_upload_payload()` matches the 4-column `economic_event_forecasts` schema in `migrations/002_analyst_schema.sql` (high risk of a second breakage in `sync-forecasts` once `group_concat` is fixed).
     - Whether `DistillAdapter` fails loudly as documented and what timestamps `services/backfill.py:synthesize_state_record()` emits.
3. **Prompts, tests, and evals omitted** (`packages/*/prompts/**`, `**/tests/**`, `**/evals/**`):
   - *Limitation:* Cannot verify prompt-to-model schema alignment, Slice 3 eval gate behavior, or whether existing test suites actually exercise PostgreSQL vs. SQLite mocks.
4. **Dispatcher PDF rendering, graphic selection, packaging, and shell wrappers omitted** (`packages/research_dispatcher/src/{pdf_generator,report_comparison}.py`, `src/graphic_selection/*`, `requirements.txt`, `schedule*.sh`, `launchd/*.plist`):
   - *Limitation:* Cannot verify that all retired Supabase feedback/viewer links were removed from `pdf_generator.py`, whether `requirements.txt` includes `psycopg` and `research-pipeline-ops`, or whether launchd plists and shell wrappers pass the expected `RESEARCH_*` and `PIPELINE_OPS_TRIGGER_SOURCE` variables.
5. **Live Mac mini runtime state omitted** (`.env*`, live `crontab`, `launchctl`, Docker containers, applied DB schema):
   - *Limitation:* Cannot confirm which services have already been repointed from `research_processing/` or which migrations are currently applied on the Mac mini.
