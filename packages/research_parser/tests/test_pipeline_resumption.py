from datetime import datetime, timedelta
from pathlib import Path
from types import MethodType, SimpleNamespace

import structlog

from src.parser.backend import BlockType, ConfidenceResult, TextBlock, TextParseResult
from src.parser.routing import ParsedDocument
from src.pipeline import Pipeline, build_source_document
from src.storage.state import ProcessingStatus, StateStore


class _FailingDrive:
    def download_file(self, file_id: str, file_name: str):
        raise AssertionError("download_file should not be called when artifacts exist")

    def list_pdfs(self, days_ago=None, since=None):
        return []


class _FailingBackend:
    def parse_text(self, file_path):
        raise AssertionError("parse_text should not be called when artifacts exist")

    def extract_figures(self, file_path):
        raise AssertionError("extract_figures should not be called when artifacts exist")


class _SourceStoreRecorder:
    def __init__(self):
        self.calls = []

    def insert_research(self, source, document_name: str, **kwargs):
        self.calls.append((source, document_name, kwargs))
        return {"document_name": document_name, "id": 1, "document_hash": "hash"}


class _OpsRecorder:
    def __init__(self):
        self.events = []
        self.heartbeats = []

    def emit_stage_event(self, **kwargs):
        self.events.append(kwargs)

    def heartbeat(self, run_key, **kwargs):
        self.heartbeats.append((run_key, kwargs))


def _build_pipeline(tmp_path, state: StateStore) -> Pipeline:
    pipeline = Pipeline.__new__(Pipeline)
    pipeline.settings = SimpleNamespace(
        artifact_base_dir=tmp_path / "artifacts",
        poll_interval_minutes=5,
        stale_processing_timeout_minutes=30,
        docling_ocr_retry=True,
        max_unfinished_attempts=3,
        ocr_worker_memory_limit_mb=None,
        ocr_worker_timeout_seconds=900,
    )
    pipeline.state = state
    pipeline.drive = _FailingDrive()
    pipeline.docling_backend = _FailingBackend()
    pipeline.docling_ocr_backend = None
    pipeline.mineru_backend = None
    pipeline.source_store = _SourceStoreRecorder()
    return pipeline


def test_build_source_document_uses_filename_identity():
    source = build_source_document(
        "drive-1",
        "2026-08-31_GS_Rates_Report.pdf",
        "body",
    )
    assert source.source == "Goldman Sachs"
    assert source.source_date == "2026-08-31"
    assert source.document_id == "drive-1"
    assert source.document_uri == "gdrive://drive-1"


def test_process_file_resumes_from_artifacts(tmp_path):
    file_id = "file-source-only"
    file_name = "2026-08-31_GS_Rates_Report.pdf"
    state = StateStore(tmp_path / "state.db")
    pipeline = _build_pipeline(tmp_path, state)

    state.start_processing(file_id, file_name)
    state.update_step(file_id, "parse", True)
    state.update_step(file_id, "boilerplate", True, ProcessingStatus.PARSING)

    artifact_dir = pipeline.settings.artifact_base_dir / file_id
    artifact_dir.mkdir(parents=True)
    (artifact_dir / "clean_text.md").write_text(
        "# Rates Outlook\n\nDuration should rally if payrolls cool.\n",
        encoding="utf-8",
    )
    (artifact_dir / "blocks.jsonl").write_text(
        "\n".join(
            [
                '{"block_type":"heading","text":"Rates Outlook","page":1,'
                '"level":1,"bbox":null}',
                '{"block_type":"paragraph","text":"Duration should rally if payrolls cool.",'
                '"page":1,"level":null,"bbox":null}',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (artifact_dir / "parse.json").write_text(
        '{"backend":"docling","confidence_score":0.9,"confidence_status":"PASS","reasons":[]}\n',
        encoding="utf-8",
    )

    assert pipeline.process_file(file_id, file_name) is True
    assert len(pipeline.source_store.calls) == 1

    stored, stored_name, stored_kwargs = pipeline.source_store.calls[0]
    assert stored_name == file_name
    assert stored.source == "Goldman Sachs"
    assert stored.source_date == "2026-08-31"
    assert stored.full_text.startswith("# Rates Outlook")
    assert stored_kwargs["artifact_context"].parse_backend == "docling"
    assert stored_kwargs["artifact_context"].blocks
    assert stored_kwargs["artifact_context"].blocks[0].text == "Rates Outlook"

    final_state = state.get_state(file_id)
    assert final_state is not None
    assert final_state.status == ProcessingStatus.COMPLETED


def test_process_file_emits_document_completion_and_heartbeat(tmp_path):
    file_id = "drive-ops-1"
    file_name = "2026-08-31_GS_Rates_Report.pdf"
    state = StateStore(tmp_path / "state.db")
    pipeline = _build_pipeline(tmp_path, state)
    ops = _OpsRecorder()
    pipeline.ops_client = ops
    pipeline.begin_ops_run("parser:test-run")

    state.start_processing(file_id, file_name)
    state.update_step(file_id, "parse", True)
    state.update_step(file_id, "boilerplate", True, ProcessingStatus.PARSING)
    artifact_dir = pipeline.settings.artifact_base_dir / file_id
    artifact_dir.mkdir(parents=True)
    (artifact_dir / "clean_text.md").write_text("Research body\n", encoding="utf-8")
    (artifact_dir / "blocks.jsonl").write_text("", encoding="utf-8")

    assert pipeline.process_file(file_id, file_name) is True

    assert [event["status"] for event in ops.events] == ["started", "succeeded"]
    assert ops.events[-1]["stage_name"] == "parser.complete"
    assert ops.events[-1]["document_key"] == f"file:{file_id}"
    assert ops.events[-1]["document_fields"] == {"document_name": file_name}
    assert ops.heartbeats[-1][0] == "parser:test-run"
    assert ops.heartbeats[-1][1]["stats"] == {
        "processed_count": 1,
        "failed_count": 0,
    }


def test_run_once_retries_old_partial_rows_before_new_files(tmp_path):
    file_id = "partial-123"
    file_name = "2026-03-14_Partial_Report.pdf"
    state = StateStore(tmp_path / "state.db")
    pipeline = _build_pipeline(tmp_path, state)

    state.start_processing(file_id, file_name)
    state.mark_partial(file_id, "storage failed: old error")

    stale_timestamp = (datetime.utcnow() - timedelta(minutes=10)).isoformat()
    with state._connect() as conn:
        conn.execute(
            "UPDATE processed_files SET updated_at = ? WHERE file_id = ?",
            (stale_timestamp, file_id),
        )
        conn.commit()

    retried = []

    def _fake_process_file(self, retry_file_id: str, retry_file_name: str) -> bool:
        retried.append((retry_file_id, retry_file_name))
        return True

    pipeline.process_file = MethodType(_fake_process_file, pipeline)

    assert pipeline.run_once() == 1
    assert retried == [(file_id, file_name)]


def test_process_file_force_reparses_instead_of_resuming(tmp_path, monkeypatch):
    file_id = "file-source-only"
    file_name = "2026-08-31_GS_Rates_Report.pdf"
    state = StateStore(tmp_path / "state.db")
    pipeline = _build_pipeline(tmp_path, state)

    state.start_processing(file_id, file_name)
    state.update_step(file_id, "parse", True)
    state.update_step(file_id, "boilerplate", True)
    state.mark_completed(file_id)

    artifact_dir = pipeline.settings.artifact_base_dir / file_id
    artifact_dir.mkdir(parents=True)
    (artifact_dir / "clean_text.md").write_text("OLD CLEAN TEXT\n", encoding="utf-8")
    (artifact_dir / "document.md").write_text("OLD DOCUMENT\n", encoding="utf-8")
    (artifact_dir / "blocks.jsonl").write_text(
        '{"block_type":"paragraph","text":"OLD CLEAN TEXT","page":1,"level":null,"bbox":null}\n',
        encoding="utf-8",
    )
    (artifact_dir / "parse.json").write_text(
        '{"backend":"docling","confidence_score":0.7,"confidence_status":"REPAIR","reasons":[]}\n',
        encoding="utf-8",
    )

    downloaded = []

    class _RecordingDrive:
        def download_file(self, got_id: str, got_name: str) -> Path:
            downloaded.append((got_id, got_name))
            path = tmp_path / got_name
            path.write_bytes(b"%PDF-1.4")
            return path

        def list_pdfs(self, days_ago=None, since=None):
            return []

    pipeline.drive = _RecordingDrive()

    def fake_parse(**_kwargs):
        blocks = [
            TextBlock(block_type=BlockType.PARAGRAPH, text="NEW BODY FROM OCR", page=1),
        ]
        return ParsedDocument(
            backend_name="docling-ocr",
            text_result=TextParseResult(blocks=blocks, raw_output="NEW BODY FROM OCR"),
            figures=[],
            confidence=ConfidenceResult(score=0.9, status="PASS", reasons=[]),
            ocr_retried=True,
            ocr_retry_reasons=["missing_pages"],
        )

    monkeypatch.setattr("src.pipeline.parse_with_optional_ocr", fake_parse)

    assert pipeline.process_file(file_id, file_name, force=True) is True
    assert downloaded == [(file_id, file_name)]

    clean_text = (artifact_dir / "clean_text.md").read_text(encoding="utf-8")
    assert "NEW BODY FROM OCR" in clean_text
    assert "OLD CLEAN TEXT" not in clean_text
    assert "NEW BODY FROM OCR" in (artifact_dir / "document.md").read_text(encoding="utf-8")

    stored, _stored_name, stored_kwargs = pipeline.source_store.calls[0]
    assert "NEW BODY FROM OCR" in stored.full_text
    assert stored_kwargs["artifact_context"].parse_backend == "docling-ocr"
    assert stored_kwargs["artifact_context"].ocr_retried is True


class _RecordingDrive(_FailingDrive):
    def __init__(self):
        self.downloads = 0

    def download_file(self, file_id: str, file_name: str):
        self.downloads += 1
        raise RuntimeError("drive unavailable")


def test_process_file_abandons_file_after_repeated_unfinished_attempts(tmp_path):
    file_id = "drive-poison-pill"
    file_name = "2026-11-01_Barclays_Power_of_ballot.pdf"
    state = StateStore(tmp_path / "state.db")
    pipeline = _build_pipeline(tmp_path, state)
    pipeline.drive = _RecordingDrive()

    for _ in range(pipeline.settings.max_unfinished_attempts):
        state.start_processing(file_id, file_name)  # each start died before finishing

    assert pipeline.process_file(file_id, file_name) is False

    final_state = state.get_state(file_id)
    assert final_state is not None
    assert final_state.status == ProcessingStatus.FAILED
    assert "unfinished attempts" in (final_state.error_message or "")
    assert state.is_processed(file_id)  # terminal: polling must not pick it up again
    assert pipeline.drive.downloads == 0


def test_process_file_still_runs_below_unfinished_attempt_cap(tmp_path):
    file_id = "drive-one-crash"
    file_name = "2026-11-01_Barclays_Power_of_ballot.pdf"
    state = StateStore(tmp_path / "state.db")
    pipeline = _build_pipeline(tmp_path, state)
    pipeline.drive = _RecordingDrive()

    state.start_processing(file_id, file_name)  # one earlier start died

    assert pipeline.process_file(file_id, file_name) is False

    assert pipeline.drive.downloads > 0
    final_state = state.get_state(file_id)
    assert final_state is not None
    assert "unfinished attempts" not in (final_state.error_message or "")


def test_ocr_backend_runs_in_an_isolated_child_not_in_the_service_process(tmp_path, monkeypatch):
    from src.parser.isolated_ocr import IsolatedOcrBackend

    state = StateStore(tmp_path / "state.db")
    pipeline = _build_pipeline(tmp_path, state)
    pipeline.settings.ocr_worker_memory_limit_mb = 1536

    def _no_in_process_converter(self):
        raise AssertionError("OCR models must not be loaded in the service process")

    monkeypatch.setattr(
        "src.parser.docling_backend.DoclingBackend._get_converter", _no_in_process_converter
    )

    log = structlog.get_logger()

    backend = pipeline._ocr_backend(log)

    assert isinstance(backend, IsolatedOcrBackend)
    assert backend._memory_limit_mb == 1536
    assert backend._timeout_seconds == 900
    assert pipeline._ocr_backend(log) is backend  # built once, reused


def _raise_if_models_load(self):
    raise AssertionError("Docling models must not be loaded in the service process")


def test_digital_backend_is_isolated_and_loads_no_models_in_the_service(monkeypatch):
    from src.parser.isolated_ocr import IsolatedOcrBackend

    monkeypatch.setattr(
        "src.parser.docling_backend.DoclingBackend._get_converter", _raise_if_models_load
    )
    settings = SimpleNamespace(
        isolate_digital_parse=True,
        ocr_worker_memory_limit_mb=2048,
        ocr_worker_timeout_seconds=900,
    )

    backend = Pipeline._build_digital_backend(settings)

    assert isinstance(backend, IsolatedOcrBackend)
    assert backend._worker.keywords == {"do_ocr": False}
    assert backend._memory_limit_mb == 2048
    assert backend._timeout_seconds == 900


def test_digital_backend_can_stay_in_process_when_isolation_is_off(monkeypatch):
    from src.parser.docling_backend import DoclingBackend

    loaded = []
    monkeypatch.setattr(
        "src.parser.docling_backend.DoclingBackend._get_converter",
        lambda self: loaded.append(True),
    )
    settings = SimpleNamespace(
        isolate_digital_parse=False,
        ocr_worker_memory_limit_mb=None,
        ocr_worker_timeout_seconds=900,
    )

    backend = Pipeline._build_digital_backend(settings)

    assert isinstance(backend, DoclingBackend)
    assert loaded == [True]
