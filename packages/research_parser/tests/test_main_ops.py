from src.main import ResearchParserService


class FakeOps:
    def __init__(self):
        self.finished = []
        self.flush_count = 0

    def start_run(self, **kwargs):
        assert kwargs["job_key"] == "parser.poll"
        return "parser:test-run"

    def finish_run(self, run_key, **kwargs):
        self.finished.append((run_key, kwargs))

    def flush(self):
        self.flush_count += 1


class FakePipeline:
    def __init__(self, *, processed=2, failed=0):
        self.processed = processed
        self.ops_failed_count = failed
        self.run_keys = []

    def begin_ops_run(self, run_key):
        self.run_keys.append(run_key)

    def run_once(self, *, since=None):
        del since
        return self.processed

    def end_ops_run(self):
        self.run_keys.append(None)


def _fake_memory(monkeypatch):
    snapshots = iter(
        [
            {"rss_mb": 100, "peak_rss_mb": 150},
            {"rss_mb": 120, "peak_rss_mb": 200},
        ]
    )
    monkeypatch.setattr("src.main._memory_snapshot", lambda: next(snapshots))


def test_poll_job_records_degraded_terminal_run(monkeypatch):
    monkeypatch.setenv("PIPELINE_OPS_TRIGGER_SOURCE", "test")
    _fake_memory(monkeypatch)
    service = ResearchParserService.__new__(ResearchParserService)
    service._running = True
    service._since = None
    service.ops = FakeOps()
    service.pipeline = FakePipeline(failed=1)

    service._poll_job()

    assert service.ops.finished == [
        (
            "parser:test-run",
            {
                "status": "degraded",
                "stats": {
                    "processed_count": 2,
                    "failed_count": 1,
                    "rss_mb_start": 100,
                    "rss_mb_end": 120,
                    "peak_rss_mb": 200,
                },
                "exit_code": 1,
            },
        )
    ]
    assert service.pipeline.run_keys == ["parser:test-run", None]
    assert service.ops.flush_count == 1


class _Settings:
    poll_interval_minutes = 5
    google_drive_folder_id = "folder"
    catchup_days = 0


class _StopScheduler:
    def add_job(self, *args, **kwargs):
        pass

    def start(self):
        raise KeyboardInterrupt


def test_run_fails_interrupted_runs_before_first_poll():
    events = []

    class RecoveringOps(FakeOps):
        def fail_interrupted_runs(self, job_key, **kwargs):
            events.append(("recover", job_key))
            return 2

        def start_run(self, **kwargs):
            events.append(("start_run", kwargs["job_key"]))
            return super().start_run(**kwargs)

    service = ResearchParserService.__new__(ResearchParserService)
    service._running = True
    service._since = None
    service.settings = _Settings()
    service.ops = RecoveringOps()
    service.pipeline = FakePipeline()
    service.scheduler = _StopScheduler()

    service.run()

    assert events == [("recover", "parser.poll"), ("start_run", "parser.poll")]


def test_failed_poll_still_records_memory(monkeypatch):
    _fake_memory(monkeypatch)

    class ExplodingPipeline(FakePipeline):
        def run_once(self, *, since=None):
            raise RuntimeError("boom")

    service = ResearchParserService.__new__(ResearchParserService)
    service._running = True
    service._since = None
    service.ops = FakeOps()
    service.pipeline = ExplodingPipeline()

    service._poll_job()

    run_key, kwargs = service.ops.finished[0]
    assert kwargs["status"] == "failed"
    assert kwargs["stats"] == {"rss_mb_start": 100, "rss_mb_end": 120, "peak_rss_mb": 200}
