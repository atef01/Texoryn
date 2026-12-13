"""FastAPI dependency providers for composed application services."""

from fastapi import Request

from app.ingestion.contracts import ProcessingJobProvider
from app.retrieval.service import AnswerService
from app.search.contracts import SearchProvider
from app.services.documents import DocumentWorkflow
from app.services.health import SystemStatusService


def get_document_workflow(request: Request) -> DocumentWorkflow:
    return request.app.state.document_workflow


def get_processing_jobs(request: Request) -> ProcessingJobProvider:
    return request.app.state.processing_queue


def get_search_provider(request: Request) -> SearchProvider:
    return request.app.state.search_service


def get_answer_service(request: Request) -> AnswerService:
    return request.app.state.answer_service


def get_system_status(request: Request) -> SystemStatusService:
    return request.app.state.system_status
