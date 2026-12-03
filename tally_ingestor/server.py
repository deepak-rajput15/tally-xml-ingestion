"""HTTP API server for Tally XML ingestion and normalized voucher retrieval."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import re
from typing import Any, Dict, Tuple
from urllib.parse import unquote, urlparse

from tally_ingestor.config import Config
from tally_ingestor.db import TallyRepository
from tally_ingestor.encoding import decode_and_sanitize_xml
from tally_ingestor.errors import AppError, MethodNotAllowedError, NotFoundError
from tally_ingestor.http_multipart import parse_multipart_file
from tally_ingestor.xml_parser import parse_tally_xml


logger = logging.getLogger("tally_ingestor")

_IMPORT_DETAIL_RE = re.compile(r"^/api/tally/imports/([^/]+)$")
_IMPORT_VOUCHERS_RE = re.compile(r"^/api/tally/imports/([^/]+)/vouchers$")


class TallyHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying shared configuration and repository."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address: Tuple[str, int], config: Config, repo: TallyRepository) -> None:
        self.config = config
        self.repo = repo
        super().__init__(server_address, TallyRequestHandler)


class TallyRequestHandler(BaseHTTPRequestHandler):
    """REST request handler exposing health, import, details, and voucher endpoints."""

    server: TallyHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Emit concise operational metadata without leaking request bodies or XML content.
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_json(self, status_code: int, payload: Dict[str, Any], *, close: bool = False) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if close:
            self.close_connection = True
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        if close:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(encoded)

    def _handle_exception(self, exc: Exception, path: str) -> None:
        if isinstance(exc, AppError):
            logger.warning(
                "request_rejected method=%s path=%s status=%s code=%s",
                self.command,
                path,
                exc.status_code,
                exc.code,
            )
            self._send_json(exc.status_code, exc.to_payload(), close=True)
            return

        logger.error(
            "internal_error method=%s path=%s error_type=%s",
            self.command,
            path,
            type(exc).__name__,
        )
        self._send_json(
            500,
            {
                "error": {
                    "code": "internal_error",
                    "message": "An unexpected internal error occurred.",
                }
            },
            close=True,
        )

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path == "/health":
                self._send_json(200, {"status": "ok", "service": "tally-xml-ingestor"})
                return

            vouchers_match = _IMPORT_VOUCHERS_RE.match(path)
            if vouchers_match:
                import_id = unquote(vouchers_match.group(1))
                payload = self.server.repo.get_import_vouchers(import_id)
                self._send_json(200, payload)
                return

            detail_match = _IMPORT_DETAIL_RE.match(path)
            if detail_match:
                import_id = unquote(detail_match.group(1))
                payload = self.server.repo.get_import_details(import_id)
                self._send_json(200, payload)
                return

            if path == "/api/tally/imports":
                raise MethodNotAllowedError(
                    "Use POST /api/tally/imports to upload a Tally XML file",
                    code="method_not_allowed",
                )

            raise NotFoundError("Endpoint not found", code="route_not_found")
        except Exception as exc:  # noqa: BLE001
            self._handle_exception(exc, path)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path != "/api/tally/imports":
                if path == "/health" or _IMPORT_DETAIL_RE.match(path) or _IMPORT_VOUCHERS_RE.match(path):
                    raise MethodNotAllowedError("Method not allowed for this route")
                raise NotFoundError("Endpoint not found", code="route_not_found")

            uploaded = parse_multipart_file(
                self.rfile,
                content_type=self.headers.get("Content-Type", ""),
                content_length_header=self.headers.get("Content-Length"),
                transfer_encoding_header=self.headers.get("Transfer-Encoding"),
                max_upload_bytes=self.server.config.max_upload_bytes,
                required_field="file",
            )

            content_hash = hashlib.sha256(uploaded.data).hexdigest().lower()
            decoded = decode_and_sanitize_xml(uploaded.data)
            parsed = parse_tally_xml(decoded.text)
            all_issues = list(decoded.issues) + list(parsed.issues)

            result, is_new = self.server.repo.persist_or_get_import(
                content_hash=content_hash,
                original_filename=uploaded.filename,
                raw_bytes=uploaded.data,
                detected_encoding=decoded.detected_encoding,
                parsed=parsed,
                issues=all_issues,
            )

            logger.info(
                "import_processed importId=%s hash=%s docType=%s duplicate=%s bytes=%d vouchers=%d",
                result["importId"],
                content_hash[:12],
                result["documentType"],
                result["duplicate"],
                len(uploaded.data),
                result["summary"]["vouchers"],
            )
            self._send_json(201 if is_new else 200, result)
        except Exception as exc:  # noqa: BLE001
            self._handle_exception(exc, path)

    def do_PUT(self) -> None:  # noqa: N802
        self._handle_exception(MethodNotAllowedError("Method not allowed"), urlparse(self.path).path)

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle_exception(MethodNotAllowedError("Method not allowed"), urlparse(self.path).path)

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle_exception(MethodNotAllowedError("Method not allowed"), urlparse(self.path).path)


def create_server(config: Config) -> TallyHTTPServer:
    """Initialize repository migrations and return a configured HTTP server."""
    repo = TallyRepository(config.db_path, config.migrations_dir)
    applied = repo.migrate()
    if applied:
        logger.info("migrations_applied versions=%s", ",".join(applied))
    return TallyHTTPServer((config.host, config.port), config, repo)
