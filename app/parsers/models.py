"""Typed results returned by parser integrations."""

from dataclasses import dataclass
from typing import Literal

ParserLanguage = Literal["ar", "fr", "en", "auto"]
Extractor = Literal["text_layer", "ocr"]


@dataclass(frozen=True, slots=True)
class ExtractedPage:
    source_filename: str
    source_path: str
    page: int
    page_count: int
    language: ParserLanguage
    extractor: Extractor
    ocr: bool
    ocr_confidence: float | None
    text: str
    text_norm: str


@dataclass(frozen=True, slots=True)
class ParserExecutionMetadata:
    exit_code: int
    elapsed_seconds: float
    stdout_bytes: int
    stderr_bytes: int
    language: ParserLanguage
    ocr_mode: Literal["never"] = "never"


@dataclass(frozen=True, slots=True)
class ParserResult:
    pages: tuple[ExtractedPage, ...]
    metadata: ParserExecutionMetadata
