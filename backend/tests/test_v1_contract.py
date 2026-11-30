"""Versioned OCR contract. Existing /api routes stay available."""

from docai.db import Document, DocumentStatus
from docai.extract.result import Extraction, FieldValue
from docai.ingest.model import BBox, Line, Page, ParsedDocument
from docai.settings import get_settings
from docai.storage import extraction_path, parsed_path, write_atomic

PDF = b"%PDF-1.7\n1 0 obj<<>>endobj\n%%EOF\n"


def test_v1_requires_the_header(client, make_tenant):
    _, headers = make_tenant()
    key = headers["X-API-Key"]
    assert client.get("/v1/contract").status_code == 401
    assert client.get(f"/v1/contract?api_key={key}").status_code == 401
    body = client.get("/v1/contract", headers=headers).json()
    assert body["data"]["auth"] == "X-API-Key"
    assert body["data"]["tenant"] == "acme"
    assert body["data"]["max_upload_mb"] == 1
    assert "data_as_of" in body


def test_v1_upload_duplicate_and_evidence_stay_in_the_tenant(client, make_tenant, session):
    _, acme = make_tenant("acme")
    _, globex = make_tenant("globex")
    created = client.post(
        "/v1/documents", headers=acme, files={"file": ("inv.pdf", PDF, "application/pdf")}
    )
    assert created.status_code == 200
    data = created.json()["data"]
    assert data["outcome"] == "created"
    assert data["status"] == "queued"
    document_id = data["document_id"]

    assert client.get(f"/v1/documents/{document_id}", headers=globex).status_code == 404
    assert client.get(f"/v1/documents/{document_id}/evidence", headers=globex).status_code == 404
    assert client.get(f"/api/documents/{document_id}", headers=globex).status_code == 404

    duplicate = client.post(
        "/v1/documents", headers=acme, files={"file": ("copy.pdf", PDF, "application/pdf")}
    )
    assert duplicate.json()["data"]["outcome"] == "duplicate"
    assert duplicate.json()["data"]["document_id"] == document_id
    assert client.get(f"/v1/documents/{document_id}/evidence", headers=acme).status_code == 409

    doc = session.get(Document, document_id)
    doc.status = DocumentStatus.EXTRACTED
    session.commit()
    settings = get_settings()
    write_atomic(
        parsed_path(settings.storage_dir, doc.tenant_id, doc.id),
        ParsedDocument(
            kind="pdf",
            pages=[
                Page(
                    number=2,
                    width=100,
                    height=100,
                    source="text",
                    lines=[
                        Line(
                            id="ln-total",
                            text="10.00",
                            bbox=BBox(x0=0.1, y0=0.2, x1=0.4, y1=0.3),
                            source="text",
                        )
                    ],
                )
            ],
        ).model_dump_json(),
    )
    write_atomic(
        extraction_path(settings.storage_dir, doc.tenant_id, doc.id),
        Extraction(
            document_type="Invoice",
            fields={
                "total": FieldValue(value="10.00", confidence=0.91, line_id="ln-total"),
                "due_date": FieldValue(value=None, confidence=0.2),
            },
        ).model_dump_json(),
    )

    evidence = client.get(f"/v1/documents/{document_id}/evidence", headers=acme).json()["data"]
    assert evidence["document_type"] == "Invoice"
    assert evidence["missing"] == ["due_date"]
    total = evidence["fields"][0]
    assert total["name"] == "total"
    assert total["value"] == "10.00"
    assert total["page"] == 2
    assert total["bbox"] == [0.1, 0.2, 0.4, 0.3]
    assert total["locator"] == "page 2"
    assert client.get(f"/api/documents/{document_id}", headers=acme).json()["status"] == "extracted"


def test_v1_rejects_an_unsupported_file_without_creating_a_document(client, make_tenant):
    _, headers = make_tenant()
    rejected = client.post(
        "/v1/documents", headers=headers, files={"file": ("notes.txt", b"hello", "text/plain")}
    )
    assert rejected.status_code == 200
    assert rejected.json()["data"]["outcome"] == "rejected"
    assert rejected.json()["data"]["document_id"] == ""
    assert client.get("/api/documents", headers=headers).json()["total"] == 0
