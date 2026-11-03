"""Allowlisted API diagnostics, without exception values or request data."""

import logging
from pathlib import Path
from traceback import walk_tb

from django.core.exceptions import BadRequest, SuspiciousOperation
from django.http import HttpResponse
from django.http.multipartparser import MultiPartParserError
from django.utils.log import log_response

logger = logging.getLogger("crypto.api.errors")


def _format_exception(exc: BaseException | None, message: str) -> str:
    # Never format source lines, messages, notes or locals, and never attach raw
    # traceback/request objects to a LogRecord. Even exception __str__ is unsafe.
    lines = [message]
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        lines.append("Traceback (most recent call last):")
        for frame, number in walk_tb(current.__traceback__):
            code = frame.f_code
            lines.append(
                f"  File {Path(code.co_filename).name!r}, "
                f"line {number}, in {code.co_name!r}"
            )
        error_type = type(current)
        lines.append(f"{error_type.__module__}.{error_type.__qualname__}: [omitted]")
        if current.__cause__ is not None:
            current = current.__cause__
        else:
            current = None if current.__suppress_context__ else current.__context__
    return "\n".join(lines)


def log_unexpected_exception(exc: BaseException, response: HttpResponse) -> None:
    # Marks this response as logged so Django will not emit a second status log.
    log_response(
        _format_exception(exc, "Unexpected API exception (values omitted)."),
        response=response,
        logger=logger,
    )


class SafeAPIErrorFilter(logging.Filter):
    """Divert API exceptions before raw data reaches Django's handlers."""

    def filter(self, record: logging.LogRecord) -> bool:
        request = getattr(record, "request", None)
        status_code = getattr(record, "status_code", None)
        if (
            status_code not in {400, 500}
            or request is None
            or not (
                request.path_info == "/api" or request.path_info.startswith("/api/")
            )
        ):
            return True
        exc = record.exc_info[1] if record.exc_info else None
        if status_code == 400:
            return self._handle_bad_request(record, exc)
        return self._handle_server_error(record, exc)

    def _handle_bad_request(
        self, record: logging.LogRecord, exc: BaseException | None
    ) -> bool:
        security_event = record.name == "django.security" or record.name.startswith(
            "django.security."
        )
        if not security_event and not isinstance(
            exc, (BadRequest, SuspiciousOperation, MultiPartParserError)
        ):
            return True
        safe_record = logging.LogRecord(
            record.name,
            record.levelno,
            __file__,
            0,
            _format_exception(
                exc, f"API HTTP 400 event from {record.name} (values omitted)."
            ),
            (),
            None,
        )
        # Scrub the original record too: additional handlers must not retain
        # its message, request, exception or arbitrary extra fields.
        record.__dict__.clear()
        record.__dict__.update(safe_record.__dict__)
        record.status_code = 400
        record.request = None
        logger.handle(record)
        return False

    def _handle_server_error(
        self, record: logging.LogRecord, exc: BaseException | None
    ) -> bool:
        if record.name == "django.security" or record.name.startswith(
            "django.security."
        ):
            message = (
                _format_exception(exc, "Unexpected API exception (values omitted).")
                if exc is not None
                else "API response: internal_server_error."
            )
            safe_record = logging.LogRecord(
                "crypto.api.errors", record.levelno, __file__, 0, message, (), None
            )
            # Sibling handlers receive the same record after this filter returns.
            record.__dict__.clear()
            record.__dict__.update(safe_record.__dict__)
            record.status_code = 500
            record.request = None
            logger.handle(record)
            return False
        response = HttpResponse(status=500)
        if exc is not None:
            log_unexpected_exception(exc, response)
        else:
            log_response(
                "API response: internal_server_error.", response=response, logger=logger
            )
        # Django's original log_response marks its real response as logged even
        # when this filter rejects the unsafe record.
        return False


class DjangoSecurityHandler(logging.Handler):
    """Preserve Django's normal handlers after filtering security descendants."""

    def emit(self, record: logging.LogRecord) -> None:
        logging.getLogger("django").handle(record)
