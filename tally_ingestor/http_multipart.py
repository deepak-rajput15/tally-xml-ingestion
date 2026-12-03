"""Size-bounded, byte-exact multipart/form-data parser without deprecated cgi."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import BinaryIO, Dict, Optional

from tally_ingestor.errors import (
    BadRequestError,
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
)


_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;\s]+))', re.IGNORECASE)
_PARAM_RE = re.compile(r'([A-Za-z0-9_-]+)=(?:"([^"]*)"|([^;\s]*))')

_MULTIPART_OVERHEAD_BYTES = 64 * 1024  # Allow up to 64 KiB for multipart framing/headers.


@dataclass(frozen=True)
class UploadedFile:
    field_name: str
    filename: Optional[str]
    content_type: Optional[str]
    data: bytes


def _extract_boundary(content_type: str) -> bytes:
    if not content_type:
        raise UnsupportedMediaTypeError(
            "Content-Type header must be multipart/form-data",
            code="missing_content_type",
        )
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "multipart/form-data":
        raise UnsupportedMediaTypeError(
            "Content-Type must be multipart/form-data",
            code="unsupported_media_type",
        )
    match = _BOUNDARY_RE.search(content_type)
    if not match:
        raise BadRequestError(
            "Missing multipart boundary in Content-Type header",
            code="missing_multipart_boundary",
        )
    boundary_str = match.group(1) or match.group(2)
    return boundary_str.encode("latin-1")


def _read_bounded_body(
    rfile: BinaryIO,
    *,
    content_length_header: Optional[str],
    transfer_encoding_header: Optional[str],
    max_body_bytes: int,
) -> bytes:
    if transfer_encoding_header and "chunked" in transfer_encoding_header.lower():
        chunks = []
        total = 0
        while True:
            size_line = rfile.readline(64)
            if not size_line:
                raise BadRequestError("Unexpected EOF in chunked request body", code="malformed_body")
            size_hex = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_hex, 16)
            except ValueError as exc:
                raise BadRequestError("Invalid chunk size in request body", code="malformed_body") from exc
            if chunk_size == 0:
                # Consume trailing CRLF after 0-length chunk.
                rfile.readline(64)
                break
            total += chunk_size
            if total > max_body_bytes:
                raise PayloadTooLargeError(
                    "Uploaded payload exceeds maximum configured size limit",
                    code="payload_too_large",
                )
            chunk = rfile.read(chunk_size)
            if len(chunk) != chunk_size:
                raise BadRequestError("Truncated chunk in request body", code="malformed_body")
            chunks.append(chunk)
            crlf = rfile.read(2)
            if crlf != b"\r\n":
                raise BadRequestError("Invalid chunk terminator in request body", code="malformed_body")
        return b"".join(chunks)

    if content_length_header is None:
        raise BadRequestError("Missing Content-Length header", code="missing_content_length")
    try:
        content_length = int(content_length_header)
    except ValueError as exc:
        raise BadRequestError("Invalid Content-Length header", code="invalid_content_length") from exc
    if content_length < 0:
        raise BadRequestError("Negative Content-Length header", code="invalid_content_length")
    if content_length > max_body_bytes:
        raise PayloadTooLargeError(
            "Uploaded payload exceeds maximum configured size limit",
            code="payload_too_large",
        )

    body = rfile.read(content_length)
    if len(body) != content_length:
        raise BadRequestError("Truncated request body", code="truncated_body")
    return body


def _parse_part_headers(raw_headers: bytes) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for line in raw_headers.splitlines():
        if b":" not in line:
            continue
        key, val = line.split(b":", 1)
        headers[key.decode("latin-1").strip().lower()] = val.decode("latin-1").strip()
    return headers


def _parse_disposition_params(disposition: str) -> Dict[str, str]:
    params: Dict[str, str] = {}
    for match in _PARAM_RE.finditer(disposition):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        params[key] = val
    return params


def parse_multipart_file(
    rfile: BinaryIO,
    *,
    content_type: str,
    content_length_header: Optional[str],
    transfer_encoding_header: Optional[str],
    max_upload_bytes: int,
    required_field: str = "file",
) -> UploadedFile:
    """Parse multipart/form-data and extract the exact raw bytes of `required_field`."""
    boundary = _extract_boundary(content_type)
    body = _read_bounded_body(
        rfile,
        content_length_header=content_length_header,
        transfer_encoding_header=transfer_encoding_header,
        max_body_bytes=max_upload_bytes + _MULTIPART_OVERHEAD_BYTES,
    )

    delimiter = b"--" + boundary
    parts = body.split(delimiter)
    if len(parts) < 3:
        raise BadRequestError("Malformed multipart/form-data body", code="malformed_multipart")

    for raw_part in parts[1:]:
        if raw_part.startswith(b"--"):
            break
        # Strip leading boundary CRLF or LF
        if raw_part.startswith(b"\r\n"):
            raw_part = raw_part[2:]
        elif raw_part.startswith(b"\n"):
            raw_part = raw_part[1:]

        sep_idx = raw_part.find(b"\r\n\r\n")
        sep_len = 4
        if sep_idx == -1:
            sep_idx = raw_part.find(b"\n\n")
            sep_len = 2
        if sep_idx == -1:
            raise BadRequestError("Malformed multipart part headers", code="malformed_multipart")

        header_bytes = raw_part[:sep_idx]
        payload = raw_part[sep_idx + sep_len :]

        # Strip exactly the single trailing line ending before the next boundary marker.
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        elif payload.endswith(b"\n"):
            payload = payload[:-1]

        headers = _parse_part_headers(header_bytes)
        disposition = headers.get("content-disposition", "")
        params = _parse_disposition_params(disposition)
        if params.get("name") == required_field:
            if len(payload) > max_upload_bytes:
                raise PayloadTooLargeError(
                    f"Uploaded file exceeds maximum limit of {max_upload_bytes} bytes",
                    code="payload_too_large",
                )
            return UploadedFile(
                field_name=required_field,
                filename=params.get("filename"),
                content_type=headers.get("content-type"),
                data=payload,
            )

    raise BadRequestError(
        f"Missing required multipart field '{required_field}'",
        code="missing_file_field",
    )
