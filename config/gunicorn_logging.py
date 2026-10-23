"""Keep Gunicorn access paths on one physical line, without query parameters."""

from datetime import timedelta
from typing import Any
from urllib.parse import quote_from_bytes, unquote_to_bytes

from gunicorn.glogging import Logger  # type: ignore[import-untyped]


class SafeAccessLogger(Logger):
    def atoms(
        self,
        resp: Any,
        req: Any,
        environ: dict[str, Any],
        request_time: timedelta,
    ) -> dict[str, Any]:
        atoms: dict[str, Any] = super().atoms(resp, req, environ, request_time)
        # req.path excludes the query and isn't rewritten by Django like PATH_INFO.
        # Canonical URL encoding prevents extra fields and physical log lines.
        atoms["U"] = quote_from_bytes(unquote_to_bytes(req.path), safe="/")
        return atoms
