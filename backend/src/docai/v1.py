"""Versioned document contract. The parser and tenant store stay on `/api`.

Jarvis polls this surface. A repeated upload of the same bytes returns the
existing document instead of creating a second job. POST is not idempotent
beyond that content hash; callers must not blind-retry it.
"""

from datetime import UTC, datetime
from pathlib import PurePath
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Security, UploadFile
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from docai.db import Document, DocumentStatus, Tenant, get_session
from docai.extract.result import Extraction
from docai.ingest.model import ParsedDocument
from docai.settings import Settings, get_settings
from docai.storage import UploadRejected, extraction_path, parsed_path, store_upload
from docai.tenants import find_by_api_key

router = APIRouter()

STATUSES = ("queued", "processing", "parsed", "extracted", "failed")
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
_api_key = APIKeyHeader(name="X-API-Key", auto_error=False)


def _tenant(session: SessionDep, api_key: Annotated[str | None, Security(_api_key)]) -> Tenant:
    tenant = find_by_api_key(session, api_key) if api_key else None
    if tenant is None:
        raise HTTPException(401, "missing or invalid API key", headers={"WWW-Authenticate": "ApiKey"})
    return tenant


TenantDep = Annotated[Tenant, Depends(_tenant)]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _envelope(data: dict) -> dict:
    return {"data": data, "data_as_of": _now(), "stale": False}


def _find(session: Session, tenant_id: str, sha256: str) -> Document | None:
    return session.scalar(select(Document).where(Document.tenant_id == tenant_id, Document.sha256 == sha256))


def _owned(session, tenant, document_id: str) -> Document:
    doc = session.get(Document, document_id)
    if doc is None or doc.tenant_id != tenant.id:
        raise HTTPException(404, "document not found")
    return doc


@router.get("/v1/contract")
def contract(tenant: TenantDep, settings: SettingsDep) -> dict:
    """Authenticated description of limits and routes. No document contents."""
    return _envelope(
        {
            "version": "2026-11-30",
            "tenant": tenant.slug,
            "auth": "X-API-Key",
            "max_upload_mb": settings.max_upload_mb,
            "max_pages": settings.max_pages,
            "statuses": list(STATUSES),
            "upload": "POST /v1/documents",
            "status": "GET /v1/documents/{document_id}",
            "evidence": "GET /v1/documents/{document_id}/evidence",
            "retry": "Do not retry POST. A duplicate sha256 returns the existing document. GET is safe to retry.",
        }
    )


@router.post("/v1/documents")
def upload_document(
    file: UploadFile, tenant: TenantDep, session: SessionDep, settings: SettingsDep
) -> dict:
    filename = PurePath(file.filename or "unnamed").name[:255] or "unnamed"
    try:
        stored = store_upload(
            file.file, filename, settings.storage_dir, tenant.id, settings.max_upload_mb * 1024 * 1024
        )
    except UploadRejected as exc:
        return _envelope({"outcome": "rejected", "document_id": "", "status": "", "error": str(exc)})

    existing = _find(session, tenant.id, stored.sha256)
    if existing is not None:
        return _envelope(_document_data(existing, outcome="duplicate"))

    doc = Document(
        tenant_id=tenant.id,
        filename=filename,
        sha256=stored.sha256,
        mime_type=stored.mime_type,
        kind=stored.kind,
        size_bytes=stored.size_bytes,
    )
    session.add(doc)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        existing = _find(session, tenant.id, stored.sha256)
        if existing is None:
            raise HTTPException(409, "duplicate upload could not be resolved") from None
        return _envelope(_document_data(existing, outcome="duplicate"))
    return _envelope(_document_data(doc, outcome="created"))


@router.get("/v1/documents/{document_id}")
def document_status(document_id: str, tenant: TenantDep, session: SessionDep) -> dict:
    return _envelope(_document_data(_owned(session, tenant, document_id), outcome=""))


@router.get("/v1/documents/{document_id}/evidence")
def document_evidence(
    document_id: str, tenant: TenantDep, session: SessionDep, settings: SettingsDep
) -> dict:
    doc = _owned(session, tenant, document_id)
    path = extraction_path(settings.storage_dir, tenant.id, doc.id)
    if doc.status != DocumentStatus.EXTRACTED or not path.exists():
        raise HTTPException(409, f"document is {doc.status}" + (f": {doc.error}" if doc.error else ""))
    extraction = Extraction.model_validate_json(path.read_text())
    parsed = _parsed(settings.storage_dir, tenant.id, doc.id)
    fields = []
    missing = []
    for name, field in extraction.fields.items():
        if field.value is None or field.value == "":
            missing.append(name)
            continue
        page, bbox, locator = _locate(parsed, field.line_id)
        fields.append(
            {
                "name": name,
                "value": str(field.value),
                "confidence": field.confidence,
                "page": page,
                "bbox": bbox,
                "locator": locator,
                "line_id": field.line_id or "",
            }
        )
    return _envelope(
        {
            "document_id": doc.id,
            "document_type": extraction.document_type,
            "status": _status_name(doc.status),
            "fields": fields,
            "missing": missing,
            "issues": extraction.issues,
        }
    )


def _status_name(status: DocumentStatus | str) -> str:
    return status.value if isinstance(status, DocumentStatus) else str(status)


def _document_data(doc: Document, *, outcome: str) -> dict:
    return {
        "outcome": outcome,
        "document_id": doc.id,
        "status": _status_name(doc.status),
        "filename": doc.filename,
        "error": doc.error or "",
    }


def _parsed(storage_dir, tenant_id: str, document_id: str) -> ParsedDocument | None:
    path = parsed_path(storage_dir, tenant_id, document_id)
    if not path.exists():
        return None
    return ParsedDocument.model_validate_json(path.read_text())


def _locate(parsed: ParsedDocument | None, line_id: str | None) -> tuple[int, list[float], str]:
    if parsed is None or not line_id:
        return 1, [0, 0, 0, 0], ""
    for page in parsed.pages:
        for line in page.lines:
            if line.id == line_id:
                box = line.bbox
                return page.number, [box.x0, box.y0, box.x1, box.y1], f"page {page.number}"
    for index, sheet in enumerate(parsed.sheets, start=1):
        if line_id.startswith(sheet.name + "!"):
            return index, [0, 0, 0, 0], line_id
    return 1, [0, 0, 0, 0], ""
