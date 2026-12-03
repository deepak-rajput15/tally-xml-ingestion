# Reliable Tally XML Ingestion Service

A zero-dependency Python 3 backend service that ingests Tally XML exports and operation responses, preserves strict parent-child ownership and source order, enforces atomic content-hash idempotency in SQLite, and exposes normalized vouchers over HTTP.

## Quick Start

Requires Python 3.9+ (uses only Python standard library modules including `sqlite3` and `xml.parsers.expat`—no third-party package installation required).

### 1. Start the Service (One Command)

```bash
python3 -m tally_ingestor
```

By default, the server listens on `http://127.0.0.1:8000`, automatically initializes the SQLite database at `./data/tally_ingestor.db`, and applies SQL migrations from `./migrations/`.

Configuration environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | Bind address |
| `PORT` | `8000` | Listen port |
| `DB_PATH` | `./data/tally_ingestor.db` | SQLite database file path |
| `MAX_UPLOAD_BYTES` | `10485760` (10 MiB) | Maximum allowed uploaded XML file size |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

### 2. Run Automated Tests (One Command)

```bash
python3 -m unittest discover -s tests -v
```

### 3. Database Setup & Migrations

Migrations live in [`migrations/001_initial.sql`](migrations/001_initial.sql) and are applied automatically in sorted filename order on server startup, tracked in the `schema_migrations` table. You can also inspect the schema or apply it manually with:

```bash
sqlite3 data/tally_ingestor.db ".tables"
```

---

## API Examples (`curl`)

### Health Check

```bash
curl -s http://127.0.0.1:8000/health
```

### Upload Tally XML (`POST /api/tally/imports`)

```bash
curl -i -X POST \
  -F "file=@fixtures/01_receipt_with_allocations.xml" \
  http://127.0.0.1:8000/api/tally/imports
```

- Returns HTTP `201` on first ingestion (`"duplicate": false`) and HTTP `200` when the exact same bytes (by lowercase SHA-256) are uploaded again (`"duplicate": true`), regardless of filename.

### Get Import Details (`GET /api/tally/imports/{importId}`)

```bash
curl -s http://127.0.0.1:8000/api/tally/imports/<importId>
```

For `RESPONSE` or `ENVELOPE/BODY/DATA/IMPORTRESULT` documents (e.g., `fixtures/03_tally_error_response.xml`), the upload succeeds with HTTP `201` (`status: "completed"`), while `tallyResponse.businessStatus` reports `"failed"` when `ERRORS > 0` or `LINEERROR` is non-empty.

### Get Normalized Vouchers (`GET /api/tally/imports/{importId}/vouchers`)

```bash
curl -s http://127.0.0.1:8000/api/tally/imports/<importId>/vouchers
```

---

## Architecture & Design Tradeoffs

### 1. XML Parsing & Direct-Parent Ownership (`tally_ingestor/xml_parser.py`)

- Uses an explicit stack-based state machine on `xml.parsers.expat` instead of generic `xml-to-dict` flattening or descendant-wide XPath queries (`.//AMOUNT`).
- Every scalar field is populated strictly from **direct children** of its owning parent frame.
- Unknown child elements (such as `<PERSISTEDVIEW>` in `fixtures/02_sales_invoice_nested.xml` or custom UDF subtrees) push an `IGNORE_SUBTREE` frame, emit an `UNNORMALIZED_CHILD_NODE` warning, and record the node path in `unknown_nodes` so nested unknown tags like `<CUSTOM><AMOUNT>` never overwrite parent values.
- Financial values (`amount`, `rate`, `actualQty`, `billedQty`) and Tally date/boolean-like strings (`isDeemedPositive`) are preserved losslessly as source strings (`TEXT`), never converted to binary floats.

### 2. Encoding & Sanitization (`tally_ingestor/encoding.py`)

- Detects BOMs in priority order (`UTF-32`, `UTF-8-BOM`, `UTF-16LE`, `UTF-16BE`), handles BOM-less UTF-16 heuristics, falls back to UTF-8 or declared Latin-1/CP1252, and rejects undecodable bytes with a structured `400`.
- Sanitizes illegal XML 1.0 numeric character references (such as `&#4;` in `fixtures/04_utf16_invalid_control_ref.xml`) and raw control characters while preserving valid whitespace (`\t`, `\n`, `\r`), emitting a `XML_CONTROL_CHAR_SANITIZED` warning, and retaining the exact original uploaded bytes in `raw_uploads`.

### 3. Relational Persistence & Atomic Idempotency (`migrations/001_initial.sql`, `tally_ingestor/db.py`)

- **Why Relational Rows over JSON Blobs:** Every relationship required by the spec (`imports -> vouchers -> ledger_entries -> bill_allocations / bank_allocations`, `vouchers -> inventory_entries -> batch_allocations / accounting_allocations`, and `rate_details`) is stored in normalized relational tables with `FOREIGN KEY ... ON DELETE CASCADE` and explicit `position` (`UNIQUE(parent_id, position)`) columns. `rate_details` uses three nullable foreign-key columns with a `CHECK` constraint enforcing that exactly one owner (`ledger_entry`, `inventory_entry`, or `accounting_allocation`) is set. This makes ownership directly queryable in SQL without sacrificing source order.
- **Atomic Idempotency:** `imports.content_hash` has a database-level `UNIQUE` constraint computed via SHA-256 over exact uploaded bytes. Writes execute inside `BEGIN IMMEDIATE` (with SQLite `WAL` mode and `busy_timeout = 15000`) and also handle `sqlite3.IntegrityError` defensively, guaranteeing concurrent uploads of identical bytes produce exactly one `imports` row and one set of vouchers.

### 4. Security Assumptions & Production Controls

Implemented in this service:
- **XXE / DTD / Billion Laughs Defense:** Expat is configured with `XML_PARAM_ENTITY_PARSING_NEVER` and explicit handlers rejecting `DOCTYPE`, `ENTITY`, `UNPARSED_ENTITY`, `NOTATION`, and external entity references (`400 xml_dtd_rejected` / `xml_entity_rejected`).
- **Bounded Memory Uploads:** `tally_ingestor/http_multipart.py` checks `Content-Length` (and chunked streaming bounds) against `MAX_UPLOAD_BYTES` before buffering unbounded payloads (`413 payload_too_large`).
- **Safe Error Handling & Logging:** Responses never include stack traces, raw XML, or local filesystem paths. Logs emit operational metadata (`importId`, truncated `contentHash`, byte count, document type) without raw accounting XML.

Additional controls recommended for production:
- Reverse proxy / TLS termination, API authentication & tenant isolation (`tenant_id` scoped `UNIQUE(tenant_id, content_hash)`), per-client rate limiting, and moving from stdlib `ThreadingHTTPServer` to an ASGI/WSGI server (e.g., `uvicorn` + `gunicorn`) behind NGINX/Envoy.
- At-rest encryption (KMS-managed keys) for raw accounting payloads and PII fields.

---

## Large-File (500 MB) Ingestion Design Note

The current core buffers a bounded upload (default 10 MiB) in memory for simplicity. To ingest a **500 MB** Tally export with bounded memory (e.g., < 64 MB RSS), a production pipeline would change four layers:

1. **Incremental Decoding & Object-Boundary Parsing:**
   - Stream incoming HTTP multipart bytes through a hashing tee (`hashlib.sha256`) directly to disk/object storage in fixed 64 KB chunks—never holding 500 MB in RAM.
   - Feed chunks through `codecs.getincrementaldecoder(encoding)()` -> incremental XML 1.0 control-char sanitizer -> `expat.ParserCreate().Parse(chunk, isfinal=False)`.
   - Yield and emit one `VoucherRecord` whenever `</VOUCHER>` closes (`EndElementHandler`), immediately clearing that voucher object after persisting it so peak parser memory stays proportional to a single voucher rather than the whole file.
2. **Database Chunking, Checkpoints, & Idempotency:**
   - Insert vouchers in micro-batches (e.g., 200 vouchers or ~2,000 child rows per DB transaction) instead of one giant 500 MB transaction (which bloats WAL/undo logs) or per-row commits (slow fsyncs).
   - Create the `imports` row first with `status = 'processing'`, `content_hash UNIQUE`, and `last_committed_voucher_index = -1`. Update `last_committed_voucher_index` at the end of each batch commit. On worker crash/restart, resume from `voucher_index > last_committed_voucher_index` (using `INSERT OR IGNORE` / deterministic `(import_id, voucher_index)` uniqueness) and flip `status = 'completed'` once EOF is reached.
3. **Raw-File Storage & Cleanup:**
   - Store the 500 MB raw payload in S3/GCS or a dedicated filesystem volume keyed by `content_hash` (`raw_uploads` stores `storage_uri` instead of a 500 MB `BLOB` inside SQLite).
   - If the upload fails mid-stream or violates limits, delete the partial temp file in a `finally` block; enforce a lifecycle/TTL policy for orphaned staging objects.
4. **Backpressure & Request Timeouts:**
   - Decouple HTTP upload from parsing/DB ingestion: `POST /api/tally/imports` streams the file to staging storage, computes SHA-256, creates/fetches the `imports` row (`202 Accepted` for new large imports), and enqueues a job to a bounded worker queue (e.g., PostgreSQL `SKIP LOCKED` or SQS/Redis). This avoids HTTP gateway timeouts (typically 30–60s) and provides natural queue-depth backpressure (`429 Too Many Requests` / `503 Service Unavailable` when workers are saturated).

---

## Optional Extensions Attempted

- **Extension 3 (Concurrency proof):** Tested 8 simultaneous threaded `POST /api/tally/imports` requests across a `threading.Barrier` uploading identical bytes; verified exactly 1 `201`, 7 `200`, identical `importId`, and 1 persisted import/voucher set.
- **Extension 4 (Richer unknown-node preservation):** Persisted unnormalized node paths and tag names in `unknown_nodes` in addition to retaining the exact raw upload bytes.
- **Extension 5 (Alternate response envelope):** Normalized `ENVELOPE/BODY/DATA/IMPORTRESULT` counters into the `tallyResponse` contract.
- *Not attempted:* Extension 1 (Per-voucher partial failure) and Extension 2 (Full 500 MB streaming/async worker pipeline).

---

## Project Status, Time Box & Production Risks

- **Approximate Active Time:** ~2.5 hours (spec review, schema & parser implementation, HTTP multipart & concurrency testing, and documentation).
- **Complete:** All required HTTP endpoints (`/health`, `POST /api/tally/imports`, `GET /api/tally/imports/{id}`, `GET /api/tally/imports/{id}/vouchers`), lossless string-preserved normalization, direct-parent tree ownership, BOM/UTF-16/control-char recovery, atomic SHA-256 idempotency, XXE/DTD protection, SQL migrations, automated behavioral + concurrency tests, and Extensions 3–5.
- **Incomplete / Out of Scope:** Async/streaming 500 MB ingestion worker, per-voucher partial-failure mode, PostgreSQL adapter, and authentication/multi-tenancy.
- **Next Steps & Production Risk of Missing Work:**
  - **SQLite single-writer bottleneck & raw BLOB growth:** Storing raw bytes in SQLite and using a single-node SQLite file works cleanly for moderate volumes, but under multi-instance horizontal scaling or large files it creates write contention and DB bloat. Moving to PostgreSQL + external object storage resolves this.
  - **Synchronous request lifecycle:** Large valid files near the upload limit could hit reverse-proxy timeouts without moving ingestion to an async `202 Accepted` worker model.
  - **Missing auth/rate limiting:** Without API authentication and per-tenant quotas, an exposed endpoint is vulnerable to unauthorized access or storage exhaustion.

---

## AI Usage Disclosure

- **Tools Used:** Antigravity AI coding assistant.
- **What AI Helped With:** Drafting the initial SQLite schema, `expat` state-machine parser, size-bounded multipart parser, test cases, and README structure.
- **What Was Personally Verified / Changed:** Inspected all 7 supplied XML fixtures and byte encodings, verified the exact normalized JSON contract against `NORMALIZED_DATA_CONTRACT.md`, caught and fixed `ThreadingHTTPServer.request_queue_size` backlog resets under simultaneous concurrent uploads, and verified all automated tests pass under both Python 3.9 and Python 3.12.
