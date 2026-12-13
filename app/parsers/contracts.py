"""Application-facing PDF parser contract."""

from pathlib import Path
from typing import Protocol, runtime_checkable

from app.parsers.models import ParserResult


@runtime_checkable
class ParserProvider(Protocol):
    """Extract and validate one PDF into the shared parser result model."""

    async def parse(self, pdf_path: str | Path) -> ParserResult: ...
