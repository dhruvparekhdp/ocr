# OCR v1 contract

`/api/*` is unchanged. `/v1` wraps the same tenant store and worker.

Authentication is the `X-API-Key` header. A key in the query string is ignored and the call is rejected.

| Call | Result |
|---|---|
| `GET /v1/contract` | Version, tenant slug, file and page limits, status names |
| `POST /v1/documents` | One file. `created`, `duplicate` (same sha256), or `rejected` |
| `GET /v1/documents/{id}` | `queued`, `processing`, `parsed`, `extracted`, or `failed` |
| `GET /v1/documents/{id}/evidence` | Fields with page, bbox, and locator once status is `extracted`. Otherwise 409 |

Responses use `data`, `data_as_of`, and `stale`. Do not retry the upload POST. A duplicate hash returns the existing document. Status and evidence GETs are safe to retry. Another tenant receives 404.
