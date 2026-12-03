"""Structured application and HTTP errors without internal detail leakage."""

from __future__ import annotations


class AppError(Exception):
    """Base structured error mapped directly to an HTTP response."""

    status_code: int = 500
    code: str = "internal_error"

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code

    def to_payload(self) -> dict:
        """Return a safe public JSON error body."""
        return {
            "error": {
                "code": self.code,
                "message": self.message,
            }
        }


class BadRequestError(AppError):
    status_code = 400
    code = "bad_request"


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class MethodNotAllowedError(AppError):
    status_code = 405
    code = "method_not_allowed"


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "unsupported_media_type"


class UnprocessableDocumentError(AppError):
    status_code = 422
    code = "unprocessable_document"
