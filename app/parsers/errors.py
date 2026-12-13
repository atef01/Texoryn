"""Typed, HTTP-independent parser errors."""

from dataclasses import dataclass
from enum import StrEnum


class ParserErrorCode(StrEnum):
    NOT_CONFIGURED = "parser_not_configured"
    EXECUTABLE_UNAVAILABLE = "parser_executable_unavailable"
    PDFIUM_INVALID = "pdfium_configuration_invalid"
    INPUT_INVALID = "parser_input_invalid"
    INPUT_TOO_LARGE = "parser_input_too_large"
    WORKSPACE_UNAVAILABLE = "parser_workspace_unavailable"
    TIMEOUT = "parser_timeout"
    OUTPUT_LIMIT = "parser_output_limit_exceeded"
    EXIT_NONZERO = "parser_exit_nonzero"
    OUTPUT_MISSING = "parser_output_missing"
    OUTPUT_INVALID = "parser_output_invalid"


@dataclass(frozen=True, slots=True)
class ParserError:
    code: ParserErrorCode
    message: str
    exit_code: int | None = None
    retryable: bool = False


class ParserExecutionError(RuntimeError):
    """Safe parser failure with structured details and no raw subprocess diagnostics."""

    def __init__(
        self,
        code: ParserErrorCode,
        message: str,
        *,
        exit_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        self.error = ParserError(
            code=code,
            message=message,
            exit_code=exit_code,
            retryable=retryable,
        )
        super().__init__(message)

    @property
    def code(self) -> ParserErrorCode:
        return self.error.code

    @property
    def exit_code(self) -> int | None:
        return self.error.exit_code
