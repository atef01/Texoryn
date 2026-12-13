"""Document upload and metadata endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import get_document_workflow, get_processing_jobs
from app.api.errors import APIError
from app.api.schemas import (
    DocumentDeleted,
    DocumentDeletedResponse,
    DocumentListData,
    DocumentListResponse,
    DocumentMetadata,
    DocumentResponse,
    ProcessingJobMetadata,
    ProcessingJobResponse,
)
from app.ingestion.contracts import ProcessingJobProvider, ProcessingQueueError
from app.persistence.contracts import DocumentRecord
from app.services.documents import DocumentWorkflow, DocumentWorkflowError
from app.storage.contracts import FileStorageError
from app.storage.documents import DocumentBusyError, DocumentNotFoundError, DocumentServiceError
from app.storage.files import UploadRejectedError

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])


def _metadata(document: DocumentRecord) -> DocumentMetadata:
    return DocumentMetadata(
        id=document.id,
        original_filename=document.original_filename,
        content_type=document.content_type,
        file_size=document.file_size,
        sha256=document.sha256,
        status=document.status,
        page_count=document.page_count,
        language=document.language,
        extractor=document.extractor,
        created_at=document.created_at,
        updated_at=document.updated_at,
        processed_at=document.processed_at,
        error_code=document.error_code,
    )


@router.post("", response_model=DocumentResponse, status_code=201)
async def upload_document(
    request: Request,
    files: Annotated[list[UploadFile], File(alias="file")],
    workflow: Annotated[DocumentWorkflow, Depends(get_document_workflow)],
) -> DocumentResponse:
    if len(files) != 1:
        raise APIError(422, "invalid_file_count", "Exactly one PDF file must be uploaded.")
    file = files[0]
    settings = request.app.state.settings
    try:
        document = await run_in_threadpool(
            workflow.upload,
            file.file,
            filename=file.filename,
            content_type=file.content_type,
            max_size_bytes=settings.max_upload_size_bytes,
        )
    except UploadRejectedError as exc:
        raise APIError(exc.status_code, exc.code, exc.message) from None
    except FileStorageError:
        raise APIError(
            500,
            "storage_error",
            "The uploaded document could not be stored.",
        ) from None
    except DocumentWorkflowError as exc:
        raise APIError(500, exc.code, exc.message) from None
    except DocumentServiceError:
        raise APIError(
            400,
            "invalid_document",
            "The uploaded document metadata is invalid.",
        ) from None
    return DocumentResponse(data=_metadata(document))


@router.get("", response_model=DocumentListResponse)
def list_documents(
    workflow: Annotated[DocumentWorkflow, Depends(get_document_workflow)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DocumentListResponse:
    try:
        documents = workflow.list_documents(limit=limit, offset=offset)
    except DocumentWorkflowError as exc:
        raise APIError(500, exc.code, exc.message) from None
    return DocumentListResponse(
        data=DocumentListData(
            documents=[_metadata(document) for document in documents],
            limit=limit,
            offset=offset,
        )
    )


@router.get("/{document_id}", response_model=DocumentResponse)
def get_document(
    document_id: str,
    workflow: Annotated[DocumentWorkflow, Depends(get_document_workflow)],
) -> DocumentResponse:
    try:
        document = workflow.get_document(document_id)
    except DocumentNotFoundError:
        raise APIError(404, "not_found", "Document was not found.") from None
    except DocumentServiceError:
        raise APIError(400, "invalid_document_id", "The document identifier is invalid.") from None
    except DocumentWorkflowError as exc:
        raise APIError(500, exc.code, exc.message) from None
    return DocumentResponse(data=_metadata(document))


@router.post(
    "/{document_id}/process",
    response_model=ProcessingJobResponse,
    status_code=202,
)
def process_document(
    request: Request,
    document_id: str,
    queue: Annotated[ProcessingJobProvider, Depends(get_processing_jobs)],
) -> ProcessingJobResponse:
    try:
        job = queue.enqueue(
            document_id,
            max_attempts=request.app.state.settings.worker_max_attempts,
        )
    except DocumentNotFoundError:
        raise APIError(404, "not_found", "Document was not found.") from None
    except ProcessingQueueError as exc:
        status_code = {
            "invalid_document_id": 400,
            "document_already_completed": 409,
            "retry_exhausted": 409,
            "processing_state_invalid": 409,
            "processing_enqueue_failed": 503,
        }.get(exc.code, 500)
        message = (
            "The document has already completed processing."
            if exc.code == "document_already_completed"
            else "The document cannot be queued for processing."
        )
        raise APIError(status_code, exc.code, message) from None
    return ProcessingJobResponse(
        data=ProcessingJobMetadata(
            id=job.id,
            document_id=job.document_id,
            status=job.status,
            attempt_count=job.attempt_count,
            max_attempts=request.app.state.settings.worker_max_attempts,
            created_at=job.created_at,
            updated_at=job.updated_at,
            completed_at=job.completed_at,
            error_code=job.error_code,
        )
    )


@router.delete("/{document_id}", response_model=DocumentDeletedResponse)
def delete_document(
    document_id: str,
    workflow: Annotated[DocumentWorkflow, Depends(get_document_workflow)],
) -> DocumentDeletedResponse:
    try:
        workflow.delete(document_id)
    except DocumentNotFoundError:
        raise APIError(404, "not_found", "Document was not found.") from None
    except DocumentBusyError:
        raise APIError(
            409,
            "processing_in_progress",
            "A queued or processing document cannot be deleted.",
        ) from None
    except DocumentServiceError:
        raise APIError(400, "invalid_document_id", "The document identifier is invalid.") from None
    except FileStorageError:
        raise APIError(
            500,
            "storage_error",
            "The document file could not be safely removed.",
        ) from None
    except DocumentWorkflowError as exc:
        raise APIError(500, exc.code, exc.message) from None
    return DocumentDeletedResponse(data=DocumentDeleted(id=document_id))
