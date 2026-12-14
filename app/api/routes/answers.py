"""Stateless, cited document-answer endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.dependencies import get_answer_service
from app.api.errors import APIError
from app.api.schemas import (
    AnswerCitationMetadata,
    AnswerData,
    AnswerRequest,
    AnswerResponse,
)
from app.llm.provider import (
    LLMProviderError,
    ProviderNotConfigured,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.retrieval.service import AnswerOutputError, AnswerService, QuestionValidationError
from app.search.contracts import SearchServiceError
from app.storage.documents import DocumentNotFoundError

router = APIRouter(prefix="/api/v1/answers", tags=["answers"])


@router.post("", response_model=AnswerResponse)
async def answer_question(
    body: AnswerRequest,
    service: Annotated[AnswerService, Depends(get_answer_service)],
) -> AnswerResponse:
    try:
        result = await service.answer(
            body.question,
            document_id=body.document_id.hex if body.document_id is not None else None,
            retrieval_mode=body.retrieval_mode,
        )
    except DocumentNotFoundError:
        raise APIError(404, "not_found", "Document was not found.") from None
    except QuestionValidationError as exc:
        status = 400 if exc.code == "invalid_document_id" else 422
        raise APIError(status, exc.code, str(exc)) from None
    except ProviderNotConfigured:
        raise APIError(
            503,
            "llm_not_configured",
            "Answer generation is not configured. Set an explicit provider and API key.",
        ) from None
    except ProviderTimeout:
        raise APIError(
            504,
            "answer_generation_timeout",
            "The answer provider did not respond in time.",
        ) from None
    except ProviderRateLimited:
        raise APIError(
            503,
            "answer_provider_rate_limited",
            "The answer provider is temporarily rate limited.",
        ) from None
    except (ProviderUnavailable, AnswerOutputError):
        raise APIError(
            502,
            "answer_provider_failed",
            "The answer could not be generated safely.",
        ) from None
    except SearchServiceError:
        raise APIError(
            503,
            "search_unavailable",
            "Document retrieval is temporarily unavailable.",
        ) from None
    except LLMProviderError:
        raise APIError(
            502,
            "answer_provider_failed",
            "The answer could not be generated safely.",
        ) from None

    return AnswerResponse(
        data=AnswerData(
            answer=result.answer,
            citations=[
                AnswerCitationMetadata(
                    document_id=citation.document_id,
                    original_filename=citation.original_filename,
                    page_number=citation.page_number,
                )
                for citation in result.citations
            ],
            retrieved_evidence_count=result.evidence_count,
            insufficient_evidence=result.insufficient_evidence,
            provider=result.provider,
            model=result.model,
        )
    )
