"""Async, bounded adapter for the external Rust PDF text parser."""

from __future__ import annotations

import asyncio
import json
import math
import os
import signal
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, cast

from app.core.config import Settings
from app.parsers.contracts import ParserProvider
from app.parsers.errors import ParserErrorCode, ParserExecutionError
from app.parsers.models import (
    ExtractedPage,
    Extractor,
    ParserExecutionMetadata,
    ParserLanguage,
    ParserResult,
)

_STDOUT_LIMIT_BYTES = 64 * 1024
_STDERR_LIMIT_BYTES = 256 * 1024
_STREAM_CHUNK_SIZE = 64 * 1024
_TERMINATION_GRACE_SECONDS = 1.0
_PARSER_DEADLINE_SECONDS = 1800
_REQUIRED_FIELDS = frozenset(
    {
        "source_filename",
        "source_path",
        "page",
        "page_count",
        "language",
        "extractor",
        "ocr",
        "ocr_confidence",
        "text",
        "text_norm",
    }
)


class _OutputLimitExceeded(Exception):
    def __init__(self, stream: str) -> None:
        self.stream = stream


class RustParserAdapter(ParserProvider):
    """Runs the configured parser with OCR disabled and validates its JSONL output."""

    def __init__(
        self,
        settings: Settings,
        *,
        language: ParserLanguage = "auto",
    ) -> None:
        if language not in {"ar", "fr", "en", "auto"}:
            raise ValueError("unsupported parser language")
        self.settings = settings
        self.language = language

    def check_available(self) -> bool:
        """Check local executable and PDFium assets without launching the parser."""
        try:
            self._resolve_executable()
            self._resolve_pdfium_dir()
        except ParserExecutionError:
            return False
        return True

    async def parse(self, pdf_path: str | Path) -> ParserResult:
        executable = self._resolve_executable()
        pdfium_dir = self._resolve_pdfium_dir()
        input_path, input_size = self._resolve_input(pdf_path)
        try:
            self.settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            raise self._error(
                ParserErrorCode.WORKSPACE_UNAVAILABLE,
                "Parser temporary workspace is unavailable.",
            ) from None

        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(
                prefix="texoryn-parser-",
                dir=self.settings.data_dir,
            ) as temporary_directory:
                work_dir = Path(temporary_directory)
                output_path = work_dir / "pages.jsonl"
                cache_dir = work_dir / "cache"
                cache_dir.mkdir(mode=0o700)
                arguments = self._build_arguments(
                    executable=executable,
                    input_path=input_path,
                    input_size=input_size,
                    pdfium_dir=pdfium_dir,
                    cache_dir=cache_dir,
                    output_path=output_path,
                )
                stdout, stderr, exit_code = await self._execute(
                    arguments,
                    work_dir=work_dir,
                    output_path=output_path,
                )
                elapsed = time.monotonic() - started
                if exit_code != 0:
                    raise self._error(
                        ParserErrorCode.EXIT_NONZERO,
                        f"PDF parser exited with status {exit_code}.",
                        exit_code=exit_code,
                    )

                pages = self._read_jsonl(output_path, input_path)
                return ParserResult(
                    pages=pages,
                    metadata=ParserExecutionMetadata(
                        exit_code=exit_code,
                        elapsed_seconds=elapsed,
                        stdout_bytes=len(stdout),
                        stderr_bytes=len(stderr),
                        language=self.language,
                    ),
                )
        except ParserExecutionError:
            raise
        except OSError:
            raise self._error(
                ParserErrorCode.WORKSPACE_UNAVAILABLE,
                "Parser temporary workspace could not be used.",
            ) from None

    def _resolve_executable(self) -> Path:
        configured = self.settings.parser_executable
        if configured is None:
            raise self._error(
                ParserErrorCode.NOT_CONFIGURED,
                "Parser executable is not configured.",
            )
        try:
            executable = configured.resolve(strict=True)
        except OSError:
            raise self._error(
                ParserErrorCode.EXECUTABLE_UNAVAILABLE,
                "Configured parser executable is unavailable.",
            ) from None
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise self._error(
                ParserErrorCode.EXECUTABLE_UNAVAILABLE,
                "Configured parser executable is unavailable.",
            )
        return executable

    def _resolve_pdfium_dir(self) -> Path:
        configured = self.settings.pdfium_dir
        if configured is None:
            raise self._error(
                ParserErrorCode.PDFIUM_INVALID,
                "An explicit PDFium directory is required.",
            )
        try:
            pdfium_dir = configured.resolve(strict=True)
        except OSError:
            raise self._error(
                ParserErrorCode.PDFIUM_INVALID,
                "Configured PDFium directory is unavailable.",
            ) from None
        if not pdfium_dir.is_dir() or not os.access(pdfium_dir, os.R_OK | os.X_OK):
            raise self._error(
                ParserErrorCode.PDFIUM_INVALID,
                "Configured PDFium directory is invalid.",
            )

        library_name = self._pdfium_library_name()
        library = pdfium_dir / library_name
        if not library.is_file() or not os.access(library, os.R_OK):
            raise self._error(
                ParserErrorCode.PDFIUM_INVALID,
                "Configured PDFium directory does not contain its expected library.",
            )
        return pdfium_dir

    @staticmethod
    def _pdfium_library_name() -> str:
        if sys.platform.startswith("linux"):
            return "libpdfium.so"
        if sys.platform == "darwin":
            return "libpdfium.dylib"
        if os.name == "nt":
            return "pdfium.dll"
        raise ParserExecutionError(
            code=ParserErrorCode.PDFIUM_INVALID,
            message="PDFium runtime is unsupported on this platform.",
        )

    def _resolve_input(self, pdf_path: str | Path) -> tuple[Path, int]:
        try:
            path = Path(pdf_path).resolve(strict=True)
            metadata = path.stat()
        except (OSError, RuntimeError, TypeError):
            raise self._error(
                ParserErrorCode.INPUT_INVALID,
                "Input PDF is unavailable.",
            ) from None
        if not stat.S_ISREG(metadata.st_mode) or not os.access(path, os.R_OK):
            raise self._error(
                ParserErrorCode.INPUT_INVALID,
                "Input PDF must be a readable regular file.",
            )
        if metadata.st_size > self.settings.max_upload_size_bytes:
            raise self._error(
                ParserErrorCode.INPUT_TOO_LARGE,
                "Input PDF exceeds the configured size limit.",
            )
        return path, metadata.st_size

    def _build_arguments(
        self,
        *,
        executable: Path,
        input_path: Path,
        input_size: int,
        pdfium_dir: Path,
        cache_dir: Path,
        output_path: Path,
    ) -> list[str]:
        max_input_mb = max(1, math.ceil(input_size / (1024 * 1024)))
        parser_deadline = max(
            1,
            min(_PARSER_DEADLINE_SECONDS, self.settings.parser_timeout_seconds - 1),
        )
        return [
            str(executable),
            str(input_path),
            "--lang",
            self.language,
            "--ocr",
            "never",
            "--pdfium-dir",
            str(pdfium_dir),
            "--cache",
            str(cache_dir),
            "--max-input-mb",
            str(max_input_mb),
            "--max-duration",
            str(parser_deadline),
            "--out",
            str(output_path),
        ]

    async def _execute(
        self,
        arguments: list[str],
        *,
        work_dir: Path,
        output_path: Path,
    ) -> tuple[bytes, bytes, int]:
        try:
            process = await asyncio.create_subprocess_exec(
                *arguments,
                cwd=work_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=os.name == "posix",
            )
        except (OSError, ValueError):
            raise self._error(
                ParserErrorCode.EXECUTABLE_UNAVAILABLE,
                "Configured parser executable could not be started.",
            ) from None

        assert process.stdout is not None
        assert process.stderr is not None
        tasks = (
            asyncio.create_task(
                self._capture_stream(process.stdout, _STDOUT_LIMIT_BYTES, "stdout")
            ),
            asyncio.create_task(
                self._capture_stream(process.stderr, _STDERR_LIMIT_BYTES, "stderr")
            ),
            asyncio.create_task(process.wait()),
            asyncio.create_task(self._monitor_output(output_path, process)),
        )
        try:
            done, pending = await asyncio.wait(
                tasks,
                timeout=self.settings.parser_timeout_seconds,
                return_when=asyncio.FIRST_EXCEPTION,
            )
            for task in done:
                task.result()
            if pending:
                await self._terminate_and_reap(process)
                raise self._error(
                    ParserErrorCode.TIMEOUT,
                    "PDF parser exceeded the configured timeout.",
                    retryable=True,
                )
        except _OutputLimitExceeded as exc:
            await self._terminate_and_reap(process)
            raise self._error(
                ParserErrorCode.OUTPUT_LIMIT,
                f"PDF parser exceeded the bounded {exc.stream} output limit.",
            ) from None
        except asyncio.CancelledError:
            await asyncio.shield(self._terminate_and_reap(process))
            raise
        finally:
            if process.returncode is None:
                await asyncio.shield(self._terminate_and_reap(process))
            await self._settle_tasks(tasks, process)

        stdout, stderr = tasks[0].result(), tasks[1].result()
        return stdout, stderr, cast(int, process.returncode)

    @staticmethod
    async def _capture_stream(
        stream: asyncio.StreamReader,
        limit: int,
        name: str,
    ) -> bytes:
        captured = bytearray()
        while chunk := await stream.read(_STREAM_CHUNK_SIZE):
            if len(captured) + len(chunk) > limit:
                raise _OutputLimitExceeded(name)
            captured.extend(chunk)
        return bytes(captured)

    @staticmethod
    async def _settle_tasks(
        tasks: tuple[asyncio.Task[Any], ...],
        process: asyncio.subprocess.Process,
    ) -> None:
        pending = [task for task in tasks if not task.done()]
        if pending:
            _done, pending = await asyncio.wait(
                pending,
                timeout=_TERMINATION_GRACE_SECONDS,
            )
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for descriptor in (1, 2):
            pipe_transport = process._transport.get_pipe_transport(descriptor)
            if pipe_transport is not None:
                pipe_transport.close()
        await asyncio.sleep(0)

    async def _monitor_output(self, output_path: Path, process: asyncio.Process) -> None:
        while process.returncode is None:
            try:
                if output_path.stat().st_size > self.settings.parser_output_max_bytes:
                    raise _OutputLimitExceeded("JSONL")
            except FileNotFoundError:
                pass
            await asyncio.sleep(0.025)

    async def _terminate_and_reap(self, process: asyncio.subprocess.Process) -> None:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            if process.returncode is None:
                try:
                    await asyncio.wait_for(
                        process.wait(),
                        timeout=_TERMINATION_GRACE_SECONDS,
                    )
                except TimeoutError:
                    pass
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
            return

        if process.returncode is not None:
            await process.wait()
            return

        try:
            process.terminate()
        except ProcessLookupError:
            pass

        try:
            await asyncio.wait_for(
                process.wait(),
                timeout=_TERMINATION_GRACE_SECONDS,
            )
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()

    def _read_jsonl(self, output_path: Path, input_path: Path) -> tuple[ExtractedPage, ...]:
        try:
            metadata = output_path.lstat()
        except OSError:
            raise self._error(
                ParserErrorCode.OUTPUT_MISSING,
                "Parser did not create its JSONL output.",
            ) from None
        if not stat.S_ISREG(metadata.st_mode) or output_path.is_symlink():
            raise self._error(
                ParserErrorCode.OUTPUT_INVALID,
                "Parser JSONL output is not a regular file.",
            )
        if metadata.st_size > self.settings.parser_output_max_bytes:
            raise self._error(
                ParserErrorCode.OUTPUT_LIMIT,
                "Parser JSONL output exceeds the configured size limit.",
            )
        if metadata.st_size == 0:
            raise self._error(
                ParserErrorCode.OUTPUT_INVALID,
                "Parser JSONL output is empty.",
            )

        pages: list[ExtractedPage] = []
        seen_pages: set[int] = set()
        declared_page_count: int | None = None
        try:
            with output_path.open("rb") as output_file:
                while line := output_file.readline(self.settings.parser_output_max_bytes + 1):
                    if output_file.tell() > self.settings.parser_output_max_bytes:
                        raise self._error(
                            ParserErrorCode.OUTPUT_LIMIT,
                            "Parser JSONL output exceeds the configured size limit.",
                        )
                    if len(line) > self.settings.parser_output_max_bytes:
                        raise self._error(
                            ParserErrorCode.OUTPUT_LIMIT,
                            "A parser JSONL record exceeds the configured size limit.",
                        )
                    if not line.endswith(b"\n"):
                        raise self._invalid_record(len(pages) + 1, "truncated JSONL line")
                    try:
                        decoded = line[:-1].decode("utf-8")
                    except UnicodeDecodeError:
                        raise self._invalid_record(
                            len(pages) + 1,
                            "record is not valid UTF-8",
                        ) from None
                    if not decoded.strip():
                        raise self._invalid_record(len(pages) + 1, "blank lines are not allowed")
                    try:
                        value = json.loads(
                            decoded,
                            object_pairs_hook=self._unique_object,
                            parse_constant=self._reject_constant,
                        )
                    except (json.JSONDecodeError, ValueError):
                        raise self._invalid_record(
                            len(pages) + 1,
                            "record is not valid strict JSON",
                        ) from None

                    page = self._validate_record(value, input_path, len(pages) + 1)
                    if page.page in seen_pages:
                        raise self._invalid_record(
                            len(pages) + 1,
                            "duplicate page number",
                        )
                    if declared_page_count is None:
                        declared_page_count = page.page_count
                    elif page.page_count != declared_page_count:
                        raise self._invalid_record(
                            len(pages) + 1,
                            "page_count is inconsistent",
                        )
                    if page.page != len(pages) + 1:
                        raise self._invalid_record(
                            len(pages) + 1,
                            "page numbers must be ordered from 1 without gaps",
                        )
                    if page.page > page.page_count:
                        raise self._invalid_record(
                            len(pages) + 1,
                            "page number exceeds page_count",
                        )
                    seen_pages.add(page.page)
                    pages.append(page)
        except ParserExecutionError:
            raise
        except OSError:
            raise self._error(
                ParserErrorCode.OUTPUT_INVALID,
                "Parser JSONL output could not be read.",
            ) from None

        if declared_page_count is None or len(pages) != declared_page_count:
            raise self._error(
                ParserErrorCode.OUTPUT_INVALID,
                "JSONL record count does not match page_count.",
            )
        return tuple(pages)

    def _validate_record(
        self,
        value: Any,
        input_path: Path,
        line_number: int,
    ) -> ExtractedPage:
        if not isinstance(value, dict):
            raise self._invalid_record(line_number, "record must be a JSON object")
        keys = frozenset(value)
        if keys != _REQUIRED_FIELDS:
            missing = _REQUIRED_FIELDS - keys
            detail = "missing required fields" if missing else "unexpected fields"
            raise self._invalid_record(line_number, detail)

        string_fields = (
            "source_filename",
            "source_path",
            "language",
            "extractor",
            "text",
            "text_norm",
        )
        for field in string_fields:
            if type(value[field]) is not str:
                raise self._invalid_record(line_number, f"{field} must be a string")
        for field in ("page", "page_count"):
            if type(value[field]) is not int:
                raise self._invalid_record(line_number, f"{field} must be an integer")
        if type(value["ocr"]) is not bool:
            raise self._invalid_record(line_number, "ocr must be a boolean")

        language = value["language"]
        if language not in {"ar", "fr", "en", "auto"}:
            raise self._invalid_record(line_number, "language is unsupported")
        if language != self.language:
            raise self._invalid_record(line_number, "language does not match the request")

        extractor = value["extractor"]
        if extractor not in {"text_layer", "ocr"}:
            raise self._invalid_record(line_number, "extractor is unsupported")
        ocr = value["ocr"]
        if ocr != (extractor == "ocr"):
            raise self._invalid_record(line_number, "extractor and ocr do not agree")
        if extractor != "text_layer" or ocr:
            raise self._invalid_record(line_number, "OCR output is forbidden by the request")

        confidence = value["ocr_confidence"]
        if confidence is not None:
            if type(confidence) not in {int, float}:
                raise self._invalid_record(line_number, "ocr_confidence must be a number or null")
            try:
                confidence_value = float(confidence)
            except (OverflowError, ValueError):
                raise self._invalid_record(
                    line_number,
                    "ocr_confidence is outside the valid range",
                ) from None
            if not math.isfinite(confidence_value) or not 0 <= confidence_value <= 100:
                raise self._invalid_record(line_number, "ocr_confidence is outside the valid range")
        if confidence is not None:
            raise self._invalid_record(line_number, "text-layer confidence must be null")

        page = value["page"]
        page_count = value["page_count"]
        if page < 1:
            raise self._invalid_record(line_number, "page numbers are 1-based")
        if page_count < 1:
            raise self._invalid_record(line_number, "page_count must be positive")
        source_path = value["source_path"]
        if source_path != str(input_path):
            raise self._invalid_record(line_number, "source_path does not match the input")
        text = value["text"]
        text_norm = value["text_norm"]
        if text_norm != self._normalize_text(text):
            raise self._invalid_record(line_number, "text_norm does not match normalized text")

        return ExtractedPage(
            source_filename=value["source_filename"],
            source_path=source_path,
            page=page,
            page_count=page_count,
            language=cast(ParserLanguage, language),
            extractor=cast(Extractor, extractor),
            ocr=ocr,
            ocr_confidence=None,
            text=text,
            text_norm=text_norm,
        )

    @staticmethod
    def _normalize_text(text: str) -> str:
        return " ".join(part for line in text.split("\n") if (part := line.strip()))

    @staticmethod
    def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON object key")
            result[key] = value
        return result

    @staticmethod
    def _reject_constant(value: str) -> None:
        raise ValueError(f"non-standard JSON constant: {value}")

    def _invalid_record(self, line_number: int, reason: str) -> ParserExecutionError:
        return self._error(
            ParserErrorCode.OUTPUT_INVALID,
            f"Invalid parser JSONL record at line {line_number}: {reason}.",
        )

    @staticmethod
    def _error(
        code: ParserErrorCode,
        message: str,
        *,
        exit_code: int | None = None,
        retryable: bool = False,
    ) -> ParserExecutionError:
        return ParserExecutionError(
            code=code,
            message=message,
            exit_code=exit_code,
            retryable=retryable,
        )
