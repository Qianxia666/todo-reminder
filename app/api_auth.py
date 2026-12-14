"""Access control for the ``/api/*`` surface.

Why this module exists
----------------------
Before it, the whole HTTP surface was anonymous: any process on the host, and any
web page open in a browser pointed at the loopback address, could read every task,
overwrite the reminder settings and make the service push messages to an
attacker-controlled webhook (``app/main.py`` had no ``Depends``, no ``Header`` and
no ``Authorization`` handling at all -- see ``findings/auth_impact.md``).

Two modes, chosen by configuration, never by the caller
-------------------------------------------------------
* **Token mode** -- ``TODO_API_TOKEN`` is set: every ``/api/*`` request must
  present it as ``Authorization: Bearer <token>`` or ``X-API-Token``. Missing ->
  401, wrong -> 403. This is the mode for any deployment that is not strictly
  loopback-only (reverse proxy, LAN, Docker with a published port).
* **Local mode** -- no token configured (the default): the browser must prove it
  can read a first-party cookie, i.e. classic double-submit CSRF. ``GET /`` and
  ``GET /tasks`` hand out ``todo_csrf`` (``SameSite=Strict``, ``Path=/``,
  ``Secure`` over https, deliberately *not* ``HttpOnly`` because the frontend has
  to echo it back in ``X-CSRF-Token``); every ``/api/*`` request must echo it in
  that header. A third-party page can neither read the cookie nor set the header,
  and a cross-site ``fetch`` carrying a custom header needs a CORS preflight this
  app never grants.

Both modes additionally reject a request whose ``Origin`` is present and does not
match the request ``Host`` (loopback origins excepted), so a hostile page cannot
even reach the token / CSRF comparison. The comparison is on the hostname only:
the same app is legitimately reachable as ``127.0.0.1`` and ``localhost`` with
different ports behind a proxy.

A reverse proxy that rewrites ``Host`` to its upstream address would otherwise
make every same-origin ``/api/*`` call look cross-origin. ``TODO_ALLOWED_ORIGINS``
therefore accepts a comma-separated allow-list (``scheme://host[:port]`` or a bare
host), and ``TODO_TRUST_PROXY=1`` lets the first ``X-Forwarded-Host`` value stand
in for ``Host``. Both are opt-in: with neither set, only the ``Host`` value and
loopback origins are accepted.

Neither mode authenticates a *person*: there is no user table, no session and no
password. That is the documented single-operator design; the threat closed here
is "another local process / another website", not "another tenant". The reasoning
and the residual risk are recorded in ``SECURITY.md``.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
from collections.abc import Callable
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Environment variable that switches the API from local mode to token mode.
AUTH_ENV_VAR = "TODO_API_TOKEN"
#: Comma-separated extra origins honoured on top of ``Host``/loopback, either
#: ``scheme://host[:port]`` or a bare host. Empty (the default) means "no extra".
ALLOWED_ORIGINS_ENV_VAR = "TODO_ALLOWED_ORIGINS"
#: Set to ``1`` when a trusted reverse proxy sets ``X-Forwarded-Host``.
TRUST_PROXY_ENV_VAR = "TODO_TRUST_PROXY"
#: Double-submit cookie handed to the browser by the two HTML pages.
CSRF_COOKIE = "todo_csrf"
#: Header the frontend / scripts must echo the cookie value in.
CSRF_HEADER = b"x-csrf-token"

_ORIGIN_HEADER = b"origin"
_HOST_HEADER = b"host"
_FORWARDED_HOST_HEADER = b"x-forwarded-host"
_COOKIE_HEADER = b"cookie"
_AUTHORIZATION_HEADER = b"authorization"
_API_TOKEN_HEADER = b"x-api-token"

#: Hostnames that are always same-site enough to accept as an `Origin`.
_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def _read_env_token() -> str:
    """Read the operator-configured token fresh on every request.

    Reading per request (instead of at import time) keeps the switch testable and
    lets an operator rotate the token with a restart rather than a code change.
    """
    return os.environ.get(AUTH_ENV_VAR, "").strip()


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _allowed_origins() -> list[str]:
    """Read ``TODO_ALLOWED_ORIGINS`` fresh on every request.

    Entries are lowercased and stripped of a trailing slash so both
    ``https://todo.example.com`` and ``todo.example.com`` shapes compare cheaply.
    """
    return [
        item.strip().lower().rstrip("/")
        for item in os.environ.get(ALLOWED_ORIGINS_ENV_VAR, "").split(",")
        if item.strip()
    ]


def _origin_is_allowlisted(origin: str, hostname: str) -> bool:
    parsed = urlsplit(origin)
    normalized_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    authority = parsed.netloc.lower()
    for entry in _allowed_origins():
        if "://" in entry:
            if entry == normalized_origin:
                return True
        elif entry in {hostname, authority}:
            return True
    return False


def _get_header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _split_host(authority: str) -> str:
    """Return the lowercased hostname of a ``Host`` header value."""
    candidate = authority.strip()
    if not candidate:
        return ""
    if candidate.startswith("["):  # IPv6 literal, e.g. ``[::1]:8000``
        end = candidate.find("]")
        return candidate[1:end].lower() if end != -1 else candidate.lower()
    return candidate.rsplit(":", 1)[0].lower() if ":" in candidate else candidate.lower()


def _request_host(scope: Scope) -> str:
    """Hostname the request claims to have been addressed to.

    Behind a trusted proxy the ``Host`` header often carries the upstream
    address, so ``TODO_TRUST_PROXY=1`` prefers the first ``X-Forwarded-Host``
    value (the one added by the outermost proxy the operator controls).
    """
    authority = _get_header(scope, _HOST_HEADER) or ""
    if _env_flag(TRUST_PROXY_ENV_VAR):
        forwarded = _get_header(scope, _FORWARDED_HOST_HEADER)
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                authority = first
    return _split_host(authority)


def _origin_allowed(scope: Scope) -> bool:
    origin = _get_header(scope, _ORIGIN_HEADER)
    if origin is None:
        # No Origin: a non-browser client (curl, the browser's own navigation,
        # the test client). The token / CSRF check below still applies.
        return True
    origin = origin.strip()
    if origin.lower() == "null":
        # Opaque origin: sandboxed iframe, file:// page, cross-site redirect.
        return False
    origin_host = (urlsplit(origin).hostname or "").lower()
    if not origin_host:
        return False
    if _origin_is_allowlisted(origin, origin_host):
        return True
    if origin_host == _request_host(scope):
        return True
    return origin_host in _LOOPBACK_HOSTNAMES


def _presented_token(scope: Scope) -> str | None:
    """Return the API token the caller presented, if any."""
    authorization = _get_header(scope, _AUTHORIZATION_HEADER)
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
    custom = _get_header(scope, _API_TOKEN_HEADER)
    if custom and custom.strip():
        return custom.strip()
    return None


def _cookie_value(scope: Scope, name: str) -> str | None:
    raw = _get_header(scope, _COOKIE_HEADER)
    if not raw:
        return None
    for part in raw.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return None


def _csrf_cookie_header(scope: Scope, value: str) -> tuple[bytes, bytes]:
    """Build the ``Set-Cookie`` pair carrying the double-submit value.

    ``HttpOnly`` is deliberately absent: the double-submit pattern *requires* the
    frontend to read the value. It is a CSRF nonce, not a credential -- leaking it
    to an XSS payload gains nothing that XSS on a same-origin page did not already
    have.
    """
    attributes = [f"{CSRF_COOKIE}={value}", "Path=/", "SameSite=Strict"]
    if scope.get("scheme") == "https":
        attributes.append("Secure")
    return (b"set-cookie", "; ".join(attributes).encode("ascii"))


async def _send_problem(
    send: Send,
    status: int,
    detail: str,
    extra_headers: list[tuple[bytes, bytes]],
) -> None:
    payload = json.dumps({"detail": detail}).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(payload)).encode("ascii")),
    ]
    headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload, "more_body": False})


class ApiAuthMiddleware:
    """Guard every ``/api/*`` request; hand the CSRF cookie to the HTML pages."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        token_provider: Callable[[], str] | None = None,
        csrf_value: str | None = None,
    ) -> None:
        self.app = app
        self._token_provider = token_provider or _read_env_token
        # One value per process: a restart invalidates outstanding cookies, which
        # is the correct blast radius for a CSRF nonce.
        self._csrf_value = csrf_value or secrets.token_urlsafe(32)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if not path.startswith("/api/"):
            # Only the HTML documents hand out the CSRF nonce; static assets are
            # anonymous, cacheable-shaped and must not start a cookie dance.
            if path.startswith("/static/"):
                await self.app(scope, receive, send)
            else:
                await self.app(scope, receive, self._page_send(scope, send))
            return

        if not _origin_allowed(scope):
            await _send_problem(send, 403, "cross-origin request rejected", [])
            return

        problem = self._authorization_problem(scope)
        if problem is not None:
            status, detail, headers = problem
            await _send_problem(send, status, detail, headers)
            return

        await self.app(scope, receive, send)

    def _authorization_problem(
        self, scope: Scope
    ) -> tuple[int, str, list[tuple[bytes, bytes]]] | None:
        """Return ``(status, detail, headers)`` when the request must be stopped."""
        token = self._token_provider().strip()
        if token:
            presented = _presented_token(scope)
            if presented is None:
                return 401, "missing access token", [(b"www-authenticate", b"Bearer")]
            if not hmac.compare_digest(presented.encode("utf-8"), token.encode("utf-8")):
                return 403, "invalid access token", []
            return None

        # Local mode: double-submit CSRF.
        echoed = _get_header(scope, CSRF_HEADER)
        stored = _cookie_value(scope, CSRF_COOKIE)
        if not echoed or not echoed.strip() or not stored:
            return 401, "missing csrf token", []
        if not hmac.compare_digest(echoed.strip().encode("utf-8"), stored.encode("utf-8")):
            return 403, "invalid csrf token", []
        return None

    def _page_send(self, scope: Scope, send: Send) -> Send:
        """Wrap ``send`` so an HTML page without the cookie gets it on the way out."""
        already_set = _cookie_value(scope, CSRF_COOKIE) == self._csrf_value

        async def send_with_cookie(message: Message) -> None:
            if (
                not already_set
                and message["type"] == "http.response.start"
                and message["status"] < 400
            ):
                message["headers"] = [
                    *message.get("headers", []),
                    _csrf_cookie_header(scope, self._csrf_value),
                ]
            await send(message)

        return send_with_cookie
