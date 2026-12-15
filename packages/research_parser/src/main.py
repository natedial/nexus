"""Main entry point for the research parser service."""

import argparse
import os
import resource
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path

import psutil
import structlog
from apscheduler.schedulers import SchedulerNotRunningError
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger
from research_pipeline_ops import PipelineOpsClient

from src.config import get_settings
from src.pipeline import Pipeline
from src.storage import warning_processor

# Configure structured logging
structlog.configure(
    processors=[
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
        warning_processor,  # Capture warnings to files
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.stdlib.BoundLogger,
    context_class=dict,
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger()

_MB = 1024 * 1024


def _memory_snapshot() -> dict[str, int]:
    """This process's resident and lifetime-peak memory in MB (not its children's)."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # ru_maxrss is bytes on macOS, kilobytes on Linux.
    peak_mb = peak // _MB if sys.platform == "darwin" else peak // 1024
    return {"rss_mb": psutil.Process().memory_info().rss // _MB, "peak_rss_mb": peak_mb}


class ResearchParserService:
    """Main service that runs the research parser on a schedule."""

    def __init__(self):
        self.settings = get_settings()
        spool_path = Path(
            os.getenv(
                "RESEARCH_PARSER_PIPELINE_OPS_SPOOL",
                str(self.settings.state_db_path.parent / "pipeline_ops_spool.db"),
            )
        ).expanduser()
        self.ops = PipelineOpsClient.from_env(
            default_spool_db_path=spool_path,
            emitted_by="research_parser",
        )
        self.ops.flush()
        self.pipeline = Pipeline(self.settings, ops_client=self.ops)
        self.scheduler = BlockingScheduler()
        self._running = True
        self._since = self._parse_since(self.settings.drive_since_date)

        # Register signal handlers for graceful shutdown
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        signal.signal(signal.SIGINT, self._handle_shutdown)

    def _handle_shutdown(self, signum, frame):
        """Handle shutdown signals gracefully."""
        logger.info("Shutdown signal received", signal=signum)
        self._running = False
        try:
            if self.scheduler.running:
                self.scheduler.shutdown(wait=False)
        except SchedulerNotRunningError:
            logger.debug("Scheduler shutdown skipped; scheduler was not running")
        except Exception as exc:
            logger.warning("Scheduler shutdown raised unexpectedly", error=str(exc))
        sys.exit(0)

    @staticmethod
    def _parse_since(value: str | None):
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            logger.warning("Invalid since date; expected YYYY-MM-DD", since=value)
            return None

    def _poll_job(self):
        """Job that runs on each polling interval."""
        if not self._running:
            return

        run_key = self.ops.start_run(
            job_key="parser.poll",
            repo_name="research_parser",
            stage_family="parser",
            run_type="poll_cycle",
            trigger_source=os.getenv("PIPELINE_OPS_TRIGGER_SOURCE", "scheduler"),
        )
        self.pipeline.begin_ops_run(run_key)
        # Memory is recorded on every run so a creeping or spiking service shows
        # up in pipeline_ops.runs.stats_json before the kernel kills it.
        start_memory = _memory_snapshot()

        def memory_stats() -> dict[str, int]:
            end = _memory_snapshot()
            return {
                "rss_mb_start": start_memory["rss_mb"],
                "rss_mb_end": end["rss_mb"],
                "peak_rss_mb": end["peak_rss_mb"],
            }

        try:
            processed = self.pipeline.run_once(since=self._since)
            failed = self.pipeline.ops_failed_count
            stats = {"processed_count": processed, "failed_count": failed, **memory_stats()}
            logger.info("Poll complete", **stats)
            self.ops.finish_run(
                run_key,
                status="degraded" if failed else "succeeded",
                stats=stats,
                exit_code=1 if failed else 0,
            )
        except Exception as exc:
            logger.exception("Error in polling job")
            self.ops.finish_run(
                run_key,
                status="failed",
                stats=memory_stats(),
                error_text=exc.__class__.__name__,
                exit_code=1,
            )
        finally:
            self.pipeline.end_ops_run()
            self.ops.flush()

    def run(self):
        """Start the service."""
        logger.info(
            "Starting Research Parser Service",
            poll_interval_minutes=self.settings.poll_interval_minutes,
            drive_folder=self.settings.google_drive_folder_id,
        )

        # A previous process may have died mid-poll (e.g. killed under memory
        # pressure), leaving its run "running" forever. Nothing else runs
        # parser.poll on this host, so fail those orphans before starting new work.
        recovered = self.ops.fail_interrupted_runs("parser.poll")
        if recovered:
            logger.warning("Failed interrupted poll runs from a previous process", count=recovered)

        # Catch up on recent files if configured
        if self._since is None and self.settings.catchup_days > 0:
            logger.info("Running catchup", days=self.settings.catchup_days)
            try:
                processed = self.pipeline.run_once(days_ago=self.settings.catchup_days)
                logger.info("Catchup complete", processed_count=processed)
            except Exception:
                logger.exception("Error in catchup")
        elif self._since is not None and self.settings.catchup_days > 0:
            logger.info(
                "Skipping catchup because --since or drive_since_date is set",
                since=self._since,
                catchup_days=self.settings.catchup_days,
            )

        # Run once immediately on startup
        self._poll_job()

        # Schedule recurring polls (no next_run_time to avoid duplicating
        # the manual poll above — first scheduled run after poll_interval)
        self.scheduler.add_job(
            self._poll_job,
            trigger=IntervalTrigger(minutes=self.settings.poll_interval_minutes),
            id="poll_drive",
            name="Poll Google Drive for new PDFs",
        )

        try:
            logger.info("Scheduler started")
            self.scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            logger.info("Service stopped")


def main():
    """Entry point."""
    parser = argparse.ArgumentParser(description="Run the Research Parser Service")
    parser.add_argument(
        "--catchup",
        type=int,
        default=None,
        help="Process files from the last N days on startup, then continue polling",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Only consider PDFs created on/after this date (YYYY-MM-DD, UTC)",
    )
    args = parser.parse_args()

    service = ResearchParserService()
    if args.catchup is not None:
        service.settings.catchup_days = args.catchup
    if args.since is not None:
        service.settings.drive_since_date = args.since
        service._since = service._parse_since(args.since)
    service.run()


if __name__ == "__main__":
    main()
