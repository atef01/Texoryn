"""Contract and process-management tests for the Rust parser adapter."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.parsers import ParserErrorCode, ParserExecutionError, RustParserAdapter


def _record(
    pdf_path: Path,
    *,
    page: int = 1,
    page_count: int = 1,
    text: str = "Page text",
    text_norm: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "source_filename": pdf_path.name,
        "source_path": str(pdf_path.resolve()),
        "page": page,
        "page_count": page_count,
        "language": "auto",
        "extractor": "text_layer",
        "ocr": False,
        "ocr_confidence": None,
        "text": text,
        "text_norm": text_norm
        if text_norm is not None
        else " ".join(part for line in text.split("\n") if (part := line.strip())),
    }
    result.update(overrides)
    return result


def _jsonl(*records: dict[str, Any], trailing_newline: bool = True) -> bytes:
    data = b"\n".join(
        json.dumps(record, separators=(",", ":"), allow_nan=True).encode("utf-8")
        for record in records
    )
    return data + (b"\n" if trailing_newline else b"")


def _make_adapter(
    tmp_path: Path,
    program: str,
    *,
    timeout: int = 5,
    output_limit: int = 128 * 1024 * 1024,
) -> tuple[RustParserAdapter, Settings, Path, Path]:
    binary_dir = tmp_path / "bin with spaces"
    binary_dir.mkdir(parents=True)
    executable = binary_dir / "fake texoryn parser"
    executable.write_text(f"#!{sys.executable}\n{program}\n", encoding="utf-8")
    executable.chmod(0o755)

    pdfium_dir = tmp_path / "pdfium runtime"
    pdfium_dir.mkdir()
    (pdfium_dir / "libpdfium.so").write_bytes(b"test-only placeholder")

    data_dir = tmp_path / "application data"
    settings = Settings(
        environment="test",
        parser_executable=executable,
        pdfium_dir=pdfium_dir,
        data_dir=data_dir,
        parser_timeout_seconds=timeout,
        parser_output_max_bytes=output_limit,
    )
    pdf_path = tmp_path / "input document with spaces.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\nfake test input\n")
    return RustParserAdapter(settings), settings, pdf_path, executable


def _payload_program(payload_path: Path, args_path: Path) -> str:
    return f"""
import json
import sys
from pathlib import Path
args = sys.argv[1:]
Path({str(args_path)!r}).write_text(json.dumps(args), encoding="utf-8")
output = Path(args[args.index("--out") + 1])
output.write_bytes(Path({str(payload_path)!r}).read_bytes())
print("captured stdout")
print("captured stderr", file=sys.stderr)
"""


def _invalid_payload(kind: str, pdf_path: Path) -> bytes:
    if kind == "empty":
        return b""
    if kind == "malformed":
        return b'{"page": nope}\n'
    if kind == "truncated":
        return _jsonl(_record(pdf_path), trailing_newline=False)
    if kind == "blank-line":
        return _jsonl(_record(pdf_path)) + b"\n"
    if kind == "duplicate-json-key":
        record_bytes = json.dumps(_record(pdf_path), separators=(",", ":")).encode()
        return record_bytes.replace(b'"page":1', b'"page":1,"page":1') + b"\n"
    if kind == "duplicate-page":
        return _jsonl(
            _record(pdf_path, page=1, page_count=2),
            _record(pdf_path, page=1, page_count=2),
        )
    if kind == "inconsistent-count":
        return _jsonl(
            _record(pdf_path, page=1, page_count=2),
            _record(pdf_path, page=2, page_count=3),
        )

    record = _record(pdf_path)
    if kind == "missing-field":
        del record["text_norm"]
    elif kind == "unknown-field":
        record["new_field"] = "unexpected"
    elif kind == "wrong-type":
        record["page"] = True
    elif kind == "page-zero":
        record["page"] = 0
    elif kind == "page-out-of-range":
        record["page"] = 2
    elif kind == "wrong-language":
        record["language"] = "fr"
    elif kind == "wrong-source-path":
        record["source_path"] = "/not/the/input.pdf"
    elif kind == "bad-normalization":
        record["text_norm"] = "not normalized"
    elif kind == "text-confidence":
        record["ocr_confidence"] = 42.0
    elif kind == "nonfinite-confidence":
        record["ocr_confidence"] = float("nan")
    elif kind == "unexpected-extractor":
        record["extractor"] = "image"
    elif kind == "ocr-enabled":
        record["extractor"] = "ocr"
        record["ocr"] = True
        record["ocr_confidence"] = 93.0
    elif kind == "incomplete-count":
        record["page_count"] = 2
    else:
        raise AssertionError(f"unknown invalid payload case: {kind}")
    return _jsonl(record)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _assert_no_workdirs(settings: Settings) -> None:
    assert not list(settings.data_dir.glob("texoryn-parser-*"))


def test_invokes_parser_with_safe_arguments_and_validates_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_shell(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("shell execution must not be used")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", reject_shell)
    pdf_path = tmp_path / "input document with spaces.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\n")
    payload = tmp_path / "parser-output.jsonl"
    payload.write_bytes(_jsonl(_record(pdf_path, text="Hello\nTexoryn")))
    args_path = tmp_path / "captured-arguments.json"
    adapter, settings, pdf_path, _executable = _make_adapter(
        tmp_path,
        _payload_program(payload, args_path),
    )

    result = _run(adapter.parse(pdf_path))

    arguments = json.loads(args_path.read_text(encoding="utf-8"))
    assert arguments[0] == str(pdf_path.resolve())
    assert arguments[arguments.index("--lang") + 1] == "auto"
    assert arguments[arguments.index("--ocr") + 1] == "never"
    assert arguments[arguments.index("--pdfium-dir") + 1] == str(settings.pdfium_dir.resolve())
    assert arguments[arguments.index("--out") + 1].startswith(str(settings.data_dir.resolve()))
    assert arguments[arguments.index("--cache") + 1].startswith(str(settings.data_dir.resolve()))
    assert "--tessdata" not in arguments
    assert "--txt-out" not in arguments
    assert result.pages[0].page == 1
    assert result.pages[0].page_count == 1
    assert result.pages[0].text_norm == "Hello Texoryn"
    assert result.metadata.ocr_mode == "never"
    assert result.metadata.stdout_bytes == len(b"captured stdout\n")
    assert result.metadata.stderr_bytes == len(b"captured stderr\n")
    _assert_no_workdirs(settings)


def test_requires_configured_executable(tmp_path: Path) -> None:
    adapter, _settings, pdf_path, _executable = _make_adapter(tmp_path, "pass")
    adapter.settings.parser_executable.unlink()
    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == ParserErrorCode.EXECUTABLE_UNAVAILABLE
    assert str(pdf_path) not in str(error.value)


def test_rejects_missing_parser_configuration(tmp_path: Path) -> None:
    adapter, _settings, pdf_path, _executable = _make_adapter(tmp_path, "pass")
    adapter.settings = Settings(environment="test", data_dir=tmp_path / "new data")
    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == ParserErrorCode.NOT_CONFIGURED


def test_rejects_invalid_explicit_pdfium_directory(tmp_path: Path) -> None:
    adapter, _settings, pdf_path, _executable = _make_adapter(tmp_path, "pass")
    (adapter.settings.pdfium_dir / "libpdfium.so").unlink()
    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == ParserErrorCode.PDFIUM_INVALID


def test_nonzero_exit_is_a_structured_error(tmp_path: Path) -> None:
    adapter, settings, pdf_path, _executable = _make_adapter(
        tmp_path,
        "import sys\nprint('private diagnostic', file=sys.stderr)\nsys.exit(17)",
    )
    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == ParserErrorCode.EXIT_NONZERO
    assert error.value.exit_code == 17
    assert "private diagnostic" not in str(error.value)
    assert str(tmp_path) not in str(error.value)
    _assert_no_workdirs(settings)


def test_timeout_terminates_and_reaps_parser(tmp_path: Path) -> None:
    adapter, settings, pdf_path, _executable = _make_adapter(
        tmp_path,
        "import time\ntime.sleep(30)",
        timeout=1,
    )
    started = time.monotonic()
    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == ParserErrorCode.TIMEOUT
    assert time.monotonic() - started < 5
    _assert_no_workdirs(settings)


def test_cancellation_terminates_parser_and_cleans_workspace(tmp_path: Path) -> None:
    adapter, settings, pdf_path, _executable = _make_adapter(
        tmp_path,
        "import time\ntime.sleep(30)",
        timeout=30,
    )

    async def cancel_parse() -> None:
        task = asyncio.create_task(adapter.parse(pdf_path))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    started = time.monotonic()
    _run(cancel_parse())
    assert time.monotonic() - started < 5
    _assert_no_workdirs(settings)


@pytest.mark.skipif(os.name != "posix", reason="process-group cleanup is POSIX-specific")
def test_timeout_kills_parser_child_processes(tmp_path: Path) -> None:
    survivor_marker = tmp_path / "child-survived"
    started_marker = tmp_path / "child-started"
    child_code = (
        "import time; from pathlib import Path; time.sleep(2); "
        f"Path({str(survivor_marker)!r}).write_text('survived')"
    )
    parent_code = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"open({str(started_marker)!r}, 'w').close(); "
        "time.sleep(30)"
    )
    adapter, _settings, pdf_path, _executable = _make_adapter(
        tmp_path,
        parent_code,
        timeout=1,
    )

    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == ParserErrorCode.TIMEOUT
    assert started_marker.exists()
    time.sleep(2.1)
    assert not survivor_marker.exists()


@pytest.mark.parametrize(
    ("payload_kind", "expected_code"),
    [
        ("missing-file", ParserErrorCode.OUTPUT_MISSING),
        ("empty", ParserErrorCode.OUTPUT_INVALID),
        ("malformed", ParserErrorCode.OUTPUT_INVALID),
        ("truncated", ParserErrorCode.OUTPUT_INVALID),
        ("blank-line", ParserErrorCode.OUTPUT_INVALID),
        ("missing-field", ParserErrorCode.OUTPUT_INVALID),
        ("unknown-field", ParserErrorCode.OUTPUT_INVALID),
        ("wrong-type", ParserErrorCode.OUTPUT_INVALID),
        ("page-zero", ParserErrorCode.OUTPUT_INVALID),
        ("page-out-of-range", ParserErrorCode.OUTPUT_INVALID),
        ("duplicate-page", ParserErrorCode.OUTPUT_INVALID),
        ("inconsistent-count", ParserErrorCode.OUTPUT_INVALID),
        ("incomplete-count", ParserErrorCode.OUTPUT_INVALID),
        ("wrong-language", ParserErrorCode.OUTPUT_INVALID),
        ("wrong-source-path", ParserErrorCode.OUTPUT_INVALID),
        ("bad-normalization", ParserErrorCode.OUTPUT_INVALID),
        ("text-confidence", ParserErrorCode.OUTPUT_INVALID),
        ("nonfinite-confidence", ParserErrorCode.OUTPUT_INVALID),
        ("unexpected-extractor", ParserErrorCode.OUTPUT_INVALID),
        ("ocr-enabled", ParserErrorCode.OUTPUT_INVALID),
        ("duplicate-json-key", ParserErrorCode.OUTPUT_INVALID),
    ],
)
def test_rejects_invalid_parser_output(
    tmp_path: Path,
    payload_kind: str,
    expected_code: ParserErrorCode,
) -> None:
    pdf_path = tmp_path / "input document with spaces.pdf"
    pdf_path.write_bytes(b"%PDF-1.7\n")
    payload_path = tmp_path / "parser-output.jsonl"
    if payload_kind == "missing-file":
        program = "pass"
    else:
        payload_path.write_bytes(_invalid_payload(payload_kind, pdf_path))
        program = _payload_program(payload_path, tmp_path / "args.json")

    adapter, _settings, pdf_path, _executable = _make_adapter(tmp_path, program)
    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == expected_code


def test_rejects_jsonl_exceeding_configured_size_limit(tmp_path: Path) -> None:
    adapter, _settings, pdf_path, _executable = _make_adapter(
        tmp_path,
        "import sys\nfrom pathlib import Path\n"
        "args=sys.argv[1:]\n"
        "Path(args[args.index('--out')+1]).write_bytes(b'x' * 8192)",
        output_limit=1024,
    )
    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == ParserErrorCode.OUTPUT_LIMIT


def test_bounds_process_stdout(tmp_path: Path) -> None:
    adapter, _settings, pdf_path, _executable = _make_adapter(
        tmp_path,
        "import sys\ndata=b'x' * (1024*1024)\nsys.stdout.buffer.write(data)\nsys.stdout.flush()",
    )
    with pytest.raises(ParserExecutionError) as error:
        _run(adapter.parse(pdf_path))
    assert error.value.code == ParserErrorCode.OUTPUT_LIMIT
