"""Byte encoding detection and XML 1.0 illegal control-character sanitization."""

from __future__ import annotations

import codecs
from dataclasses import dataclass
import re
from typing import List, Optional

from tally_ingestor.errors import BadRequestError


_XML_ENCODING_DECL_RE = re.compile(
    br'^\s*<\?xml[^>]*encoding=["\']([A-Za-z0-9._-]+)["\']', re.IGNORECASE
)
_NUMERIC_CHAR_REF_RE = re.compile(r"&#(?:x([0-9a-fA-F]+)|([0-9]+));")


@dataclass(frozen=True)
class IssueRecord:
    """Warning or error generated during decoding, sanitization, or parsing."""

    severity: str
    code: str
    message: str
    path: Optional[str] = None
    voucher_index: Optional[int] = None


@dataclass(frozen=True)
class DecodedXml:
    """Result of decoding and sanitizing raw uploaded XML bytes."""

    text: str
    detected_encoding: str
    issues: List[IssueRecord]


def is_valid_xml_1_0_codepoint(cp: int) -> bool:
    """Return True if Unicode code point is legal in XML 1.0."""
    return (
        cp == 0x9
        or cp == 0xA
        or cp == 0xD
        or (0x20 <= cp <= 0xD7FF)
        or (0xE000 <= cp <= 0xFFFD)
        or (0x10000 <= cp <= 0x10FFFF)
    )


def decode_xml_bytes(raw_bytes: bytes) -> tuple[str, str]:
    """Decode raw bytes to str and report the detected encoding."""
    if not raw_bytes:
        raise BadRequestError("Uploaded XML file is empty", code="empty_upload")

    # Reject UTF-32 BOM explicitly unless valid, checking 4-byte BOMs before 2-byte UTF-16 BOMs.
    if raw_bytes.startswith(codecs.BOM_UTF32_LE):
        try:
            return raw_bytes[4:].decode("utf-32-le"), "UTF-32LE"
        except UnicodeDecodeError as exc:
            raise BadRequestError("Invalid UTF-32LE byte sequence", code="invalid_encoding") from exc
    if raw_bytes.startswith(codecs.BOM_UTF32_BE):
        try:
            return raw_bytes[4:].decode("utf-32-be"), "UTF-32BE"
        except UnicodeDecodeError as exc:
            raise BadRequestError("Invalid UTF-32BE byte sequence", code="invalid_encoding") from exc

    if raw_bytes.startswith(codecs.BOM_UTF8):
        try:
            return raw_bytes.decode("utf-8-sig"), "UTF-8-BOM"
        except UnicodeDecodeError as exc:
            raise BadRequestError("Invalid UTF-8 byte sequence after BOM", code="invalid_encoding") from exc

    if raw_bytes.startswith(codecs.BOM_UTF16_LE):
        try:
            return raw_bytes.decode("utf-16"), "UTF-16LE"
        except UnicodeDecodeError as exc:
            raise BadRequestError("Invalid UTF-16LE byte sequence", code="invalid_encoding") from exc

    if raw_bytes.startswith(codecs.BOM_UTF16_BE):
        try:
            return raw_bytes.decode("utf-16"), "UTF-16BE"
        except UnicodeDecodeError as exc:
            raise BadRequestError("Invalid UTF-16BE byte sequence", code="invalid_encoding") from exc

    # BOM-less UTF-16 heuristic (e.g. '<?' or '<E' encoded in 16-bit units)
    if len(raw_bytes) >= 4:
        if raw_bytes[0:2] == b"<\x00" and raw_bytes[3] == 0:
            try:
                return raw_bytes.decode("utf-16-le"), "UTF-16LE"
            except UnicodeDecodeError as exc:
                raise BadRequestError("Invalid UTF-16LE byte sequence", code="invalid_encoding") from exc
        if raw_bytes[0:2] == b"\x00<" and raw_bytes[2] == 0:
            try:
                return raw_bytes.decode("utf-16-be"), "UTF-16BE"
            except UnicodeDecodeError as exc:
                raise BadRequestError("Invalid UTF-16BE byte sequence", code="invalid_encoding") from exc

    try:
        return raw_bytes.decode("utf-8"), "UTF-8"
    except UnicodeDecodeError:
        pass

    decl_match = _XML_ENCODING_DECL_RE.match(raw_bytes[:256])
    if decl_match:
        declared = decl_match.group(1).decode("ascii", errors="ignore").upper()
        if declared in {"ISO-8859-1", "LATIN1", "LATIN-1", "WINDOWS-1252", "CP1252"}:
            codec = "cp1252" if declared in {"WINDOWS-1252", "CP1252"} else "iso-8859-1"
            try:
                return raw_bytes.decode(codec), declared
            except UnicodeDecodeError as exc:
                raise BadRequestError(
                    f"Unable to decode XML using declared encoding {declared}",
                    code="invalid_encoding",
                ) from exc

    raise BadRequestError(
        "Unable to decode XML bytes as UTF-8 or UTF-16",
        code="invalid_encoding",
    )


def sanitize_xml_1_0(text: str) -> tuple[str, List[IssueRecord]]:
    """Strip illegal XML 1.0 numeric character references and control chars, recording a warning."""
    removed_refs: List[str] = []

    def _replace_ref(match: re.Match[str]) -> str:
        hex_part, dec_part = match.group(1), match.group(2)
        cp = int(hex_part, 16) if hex_part is not None else int(dec_part, 10)
        if is_valid_xml_1_0_codepoint(cp):
            return match.group(0)
        removed_refs.append(match.group(0))
        return ""

    sanitized = _NUMERIC_CHAR_REF_RE.sub(_replace_ref, text)

    raw_control_count = 0
    cleaned_chars: List[str] = []
    for ch in sanitized:
        if is_valid_xml_1_0_codepoint(ord(ch)):
            cleaned_chars.append(ch)
        else:
            raw_control_count += 1
    if raw_control_count:
        sanitized = "".join(cleaned_chars)

    issues: List[IssueRecord] = []
    total_removed = len(removed_refs) + raw_control_count
    if total_removed > 0:
        sample = ", ".join(dict.fromkeys(removed_refs[:3]))
        detail = f" (examples: {sample})" if sample else ""
        issues.append(
            IssueRecord(
                severity="warning",
                code="XML_CONTROL_CHAR_SANITIZED",
                message=(
                    f"Sanitized {total_removed} illegal XML 1.0 control character(s)/reference(s)"
                    f"{detail}; original raw bytes were retained."
                ),
            )
        )
    return sanitized, issues


def decode_and_sanitize_xml(raw_bytes: bytes) -> DecodedXml:
    """Decode raw XML bytes and sanitize XML 1.0 illegal control characters."""
    text, encoding = decode_xml_bytes(raw_bytes)
    sanitized_text, issues = sanitize_xml_1_0(text)
    return DecodedXml(
        text=sanitized_text,
        detected_encoding=encoding,
        issues=issues,
    )
