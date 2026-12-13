"""Independent worker that runs the Rust parser for durable queued jobs."""

import asyncio
import logging
import signal
from uuid import uuid4

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.ingestion.queue import ClaimedJob, ProcessingQueue, ProcessingQueueError
from app.parsers import ParserExecutionError, RustParserAdapter
from app.storage.files import FileStorageError, LocalFileStorage, StoredFileMissingError

logger = logging.getLogger("texoryn.worker")


class DocumentWorker:
    """Processes one claimed job at a time; multiple processes coordinate in SQLite."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        settings: Settings,
        *,
        queue: ProcessingQueue | None = None,
        files: LocalFileStorage | None = None,
        parser: RustParserAdapter | None = None,
    ) -> None:
        if settings.document_storage_dir is None:
            raise ValueError("document storage path is not configured")
        self._settings = settings
        self._queue = queue or ProcessingQueue(sessions)
        self._files = files or LocalFileStorage(settings.document_storage_dir)
        self._parser = parser or RustParserAdapter(settings)
        self._worker_id = uuid4().hex

    async def run_once(self) -> bool:
        """Claim and process at most one job; return whether a job was found."""
        lease_seconds = self._settings.worker_lease_seconds
        if lease_seconds is None:
            raise RuntimeError("worker lease duration is not configured")
        job = self._queue.claim_next(
            worker_id=self._worker_id,
            max_attempts=self._settings.worker_max_attempts,
            lease_seconds=lease_seconds,
        )
        if job is None:
            return False
        await self._process(job)
        return True

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Poll until SIGINT/SIGTERM or an optional shutdown event is set."""
        stop = stop_event or asyncio.Event()
        loop = asyncio.get_running_loop()
        installed_signals: list[signal.Signals] = []
        if stop_event is None:
            for signum in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(signum, stop.set)
                    installed_signals.append(signum)
                except (NotImplementedError, RuntimeError):
                    continue
        try:
            while not stop.is_set():
                if await self.run_once():
                    continue
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=self._settings.worker_poll_interval_seconds,
                    )
                except TimeoutError:
                    pass
        finally:
            for signum in installed_signals:
                loop.remove_signal_handler(signum)

    async def _process(self, job: ClaimedJob) -> None:
        try:
            pdf_path = self._files.resolve_for_read(job.storage_key)
            result = await self._parser.parse(pdf_path)
            if not result.pages:
                self._queue.fail(
                    job.id,
                    worker_id=job.worker_id,
                    error_code="parser_output_invalid",
                )
                return
            self._queue.complete(job.id, worker_id=job.worker_id, pages=result.pages)
        except asyncio.CancelledError:
            await asyncio.shield(
                asyncio.to_thread(
                    self._queue.interrupt,
                    job.id,
                    worker_id=job.worker_id,
                    max_attempts=self._settings.worker_max_attempts,
                )
            )
            raise
        except StoredFileMissingError:
            self._fail(job, "stored_pdf_missing")
        except FileStorageError:
            self._fail(job, "stored_pdf_unavailable")
        except ParserExecutionError as exc:
            self._fail(job, exc.code.value)
        except ProcessingQueueError as exc:
            logger.error(
                "Processing job could not be completed",
                extra={"job_id": job.id, "error_code": exc.code},
            )
        except Exception:
            self._fail(job, "processing_persistence_failed")

    def _fail(self, job: ClaimedJob, error_code: str) -> None:
        try:
            self._queue.fail(job.id, worker_id=job.worker_id, error_code=error_code)
        except ProcessingQueueError as exc:
            logger.error(
                "Processing job failure could not be recorded",
                extra={"job_id": job.id, "error_code": exc.code},
            )
            return
        logger.error(
            "Document processing failed",
            extra={"job_id": job.id, "document_id": job.document_id, "error_code": error_code},
        )
