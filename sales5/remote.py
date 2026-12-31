"""Authenticated stateless HTTP transport and portable response metadata.

Only registered path metadata is transformed. Extracted source text, excerpts,
quotes and their limitations remain verbatim and can themselves contain paths.
"""
import hmac
import os
from pathlib import PurePosixPath, PureWindowsPath
import re
from urllib.parse import urlsplit

from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


DEFAULT_ALLOWED_HOSTS = ("localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*")
_PATH_KEYS = {"path", "file", "filename", "image", "images", "output", "converted", "cache", "directory"}
_OMIT = object()


def _absolute_local_path(value):
    return isinstance(value, str) and (value.lower().startswith("file:") or value.startswith(("/", "\\"))
                                      or bool(PureWindowsPath(value).drive))


def portable_metadata(value):
    """Copy JSON results, removing local path metadata at every nesting level.

    Source paths and generated search citations use their registered relative
    paths. Absolute cache, conversion and review image paths are omitted because
    those artifacts are absent from the deployment snapshot. This does not redact
    arbitrary strings, source text or source quotes.
    """
    def transform(item, key=""):
        if isinstance(item, list):
            return [child for entry in item if (child := transform(entry, key)) is not _OMIT]
        if not isinstance(item, dict):
            path_key = key in _PATH_KEYS or key.endswith(("_path", "_paths", "_root", "_file", "_directory"))
            return _OMIT if path_key and _absolute_local_path(item) else item
        relative = item.get("relative_path")
        if not isinstance(relative, str) or not relative or _absolute_local_path(relative) or ".." in PurePosixPath(relative.replace("\\", "/")).parts:
            relative = None
        else:
            relative = relative.replace("\\", "/")
        result = {}
        for name, entry in item.items():
            if name == "source_root":
                continue
            if name == "source_path" and _absolute_local_path(entry):
                if relative:
                    result[name] = relative
                continue
            if name == "citation" and isinstance(entry, str):
                source = item.get("source_path")
                if isinstance(source, str) and _absolute_local_path(source) and entry.startswith(source):
                    if relative:
                        result[name] = relative + entry[len(source):]
                    continue
                if _absolute_local_path(entry):
                    if relative:
                        result[name] = f"{relative} [{item['locator']}]" if item.get("locator") else relative
                    continue
            child = transform(entry, name)
            if child is not _OMIT:
                result[name] = child
        return result

    return transform(value)


class BearerTokenMiddleware:
    """Reject unauthenticated requests before dispatching the MCP protocol."""

    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self._expected = token.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        values = [value for key, value in scope.get("headers", []) if key.lower() == b"authorization"]
        scheme, separator, presented = values[0].partition(b" ") if len(values) == 1 else (b"", b"", b"")
        matches = hmac.compare_digest(presented, self._expected)
        if not (scheme.lower() == b"bearer" and separator and matches):
            response = JSONResponse({"error": "Unauthorized"}, status_code=401,
                                    headers={"WWW-Authenticate": 'Bearer realm="sales5"', "Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _allowlist(variable, supplied, defaults, *, origins=False):
    raw = supplied if supplied is not None else os.environ.get(variable)
    values = list(defaults) if raw is None else [part.strip() for part in raw.split(",") if part.strip()] if isinstance(raw, str) else list(raw)
    if not values and not origins:
        raise ValueError(f"{variable} must list explicit hosts")
    for value in values:
        valid = isinstance(value, str) and not re.search(r"\s", value)
        authority = value
        if origins and valid:
            parsed = urlsplit(value)
            valid = parsed.scheme in {"http", "https"} and not parsed.path and not parsed.query and not parsed.fragment
            authority = parsed.netloc
        if valid:
            # Wildcards may only stand for a port on one explicit hostname.
            bounded = authority[:-2] if authority.endswith(":*") else authority
            valid = bool(bounded) and "*" not in bounded and "/" not in bounded and "@" not in bounded
            try:
                parsed = urlsplit("//" + bounded)
                valid = valid and bool(parsed.hostname) and not parsed.path and not parsed.query and not parsed.fragment
                if parsed.port is not None:
                    valid = valid and 1 <= parsed.port <= 65535
            except ValueError:
                valid = False
        if not valid:
            raise ValueError(f"{variable} must contain explicit {'http(s) origins' if origins else 'hosts'}; only :* port wildcards are allowed")
    return values


def build_http_app(db_path, *, token=None, allowed_hosts=None, allowed_origins=None):
    """Build /mcp with mandatory shared authentication and host protection.

    Environment allowlists are comma separated. Defaults allow loopback Hosts
    only and reject every supplied browser Origin; nonbrowser clients omit it.
    """
    token = os.environ.get("SALES5_API_TOKEN") if token is None else token
    if not isinstance(token, str) or len(token) < 32 or not re.fullmatch(r"[\x21-\x7e]+", token):
        raise ValueError("SALES5_API_TOKEN is required and must contain at least 32 visible ASCII characters without whitespace")
    hosts = _allowlist("SALES5_ALLOWED_HOSTS", allowed_hosts, DEFAULT_ALLOWED_HOSTS)
    origins = _allowlist("SALES5_ALLOWED_ORIGINS", allowed_origins, (), origins=True)
    from .server import build_server
    server = build_server(db_path, portable=True, stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                     allowed_hosts=hosts, allowed_origins=origins))
    app = server.streamable_http_app()
    app.add_middleware(BearerTokenMiddleware, token=token)
    return app
