"""Owner-approved OAuth for the optional Gemini HTTPS MCP connector."""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastmcp.server.auth.auth import AccessToken, OAuthProvider, TokenHandler
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.token import TokenErrorResponse
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import RequestBodyLimitMiddleware
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

MCP_PATH = "/mcp"
PAIR_PATH = "/oauth/pair"
DISCOVERY_PATH = "/.well-known/oauth-authorization-server"
OAUTH_PATHS = frozenset({
    MCP_PATH, PAIR_PATH, DISCOVERY_PATH, "/.well-known/oauth-protected-resource/mcp",
    "/authorize", "/register", "/token", "/revoke",
})
SCOPES = ["mcp"]
PAIR_TTL = 10 * 60
CODE_TTL = 5 * 60
ACCESS_TTL = 60 * 60
REFRESH_TTL = 30 * 24 * 60 * 60
UNPAIRED_CLIENT_TTL = 60 * 60
BODY_LIMIT = 16 * 1024
MAX_UNPAIRED_CLIENTS = 256
REGISTRATIONS_PER_MINUTE = 24

# https://developers.google.com/connected-apps/mcp/oauth
GOOGLE_CALLBACK_ORIGINS = tuple(
    f"https://oauth-redirect{environment}.googleusercontent.com"
    for environment in ("", "-sandbox", "-test")
)
GOOGLE_CALLBACK_PATH = re.compile(r"/[ra]/[A-Za-z0-9._~-]+")
BROWSER_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self' " + " ".join(GOOGLE_CALLBACK_ORIGINS)
    ),
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


OPAQUE_CODE = re.compile(r"[A-Za-z0-9_-]{43}")
PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")


def _valid_callback(uri: str) -> bool:
    parsed = urlsplit(uri)
    return (
        len(uri) <= 512
        and f"{parsed.scheme}://{parsed.netloc}" in GOOGLE_CALLBACK_ORIGINS
        and not parsed.query and not parsed.fragment
        and GOOGLE_CALLBACK_PATH.fullmatch(parsed.path) is not None
    )


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class OAuthState:
    """SQLite state in the gateway's private local directory, shared with its CLI."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS clients (
                    id TEXT PRIMARY KEY, resource TEXT NOT NULL, metadata TEXT NOT NULL,
                    registered REAL NOT NULL, pending_until REAL
                );
                CREATE TABLE IF NOT EXISTS credentials (
                    key TEXT PRIMARY KEY, kind TEXT NOT NULL,
                    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
                    expires REAL NOT NULL, data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS credentials_client ON credentials(client_id, kind, expires);
                CREATE TABLE IF NOT EXISTS pairing (
                    id INTEGER PRIMARY KEY CHECK (id = 1), digest TEXT NOT NULL, expires REAL NOT NULL
                );
            """)

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def new_pairing_code(self) -> str:
        code = secrets.token_urlsafe(24)
        with self.connect(write=True) as db:
            db.execute("INSERT OR REPLACE INTO pairing VALUES (1, ?, ?)", (_digest(code), time.time() + PAIR_TTL))
        return code

    def revoke_all(self) -> None:
        with self.connect(write=True) as db:
            db.execute("DELETE FROM clients")
            db.execute("DELETE FROM pairing")


class ConnectorTokenHandler(TokenHandler):
    def __init__(self, provider: GeminiOAuthProvider) -> None:
        super().__init__(provider, ClientAuthenticator(provider))
        self.resource = provider.resource

    async def handle(self, request: Request) -> Response:
        form = await request.form(max_files=0, max_fields=20)
        resources = form.getlist("resource")
        if resources and resources != [self.resource]:
            return self.response(TokenErrorResponse(error="invalid_target"))
        if form.get("grant_type") == "authorization_code":
            verifier = form.get("code_verifier")
            if not isinstance(verifier, str) or not PKCE_VERIFIER.fullmatch(verifier):
                return self.response(TokenErrorResponse(error="invalid_request", error_description="Invalid PKCE verifier"))
        return await super().handle(request)


class GeminiOAuthProvider(OAuthProvider):
    def __init__(self, base_url: str, state: OAuthState) -> None:
        url = urlsplit(base_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment or "\\" in base_url):
            raise ValueError("Gemini OAuth requires an HTTPS origin")
        self.registration_options = ClientRegistrationOptions(
            enabled=True, valid_scopes=SCOPES, default_scopes=SCOPES,
        )
        self.token_revocation = RevocationOptions(enabled=True)
        self.oauth_base = AnyHttpUrl(base_url.rstrip("/"))
        super().__init__(
            base_url=self.oauth_base,
            required_scopes=SCOPES,
            client_registration_options=self.registration_options,
            revocation_options=self.token_revocation,
        )
        self.state = state
        self.origin = str(self.base_url).rstrip("/")
        self.resource = self.origin + MCP_PATH

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        metadata = build_metadata(
            self.oauth_base, self.service_documentation_url, self.registration_options, self.token_revocation,
        )
        metadata.authorization_response_iss_parameter_supported = True
        token = ConnectorTokenHandler(self)
        registration = RegistrationHandler(self, self.registration_options)

        async def register(request: Request) -> Response:
            response = await registration.handle(request)
            response.headers["Cache-Control"] = "no-store"
            return response

        for route in routes:
            if route.path == DISCOVERY_PATH:
                route.app = cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"])
            if route.path == "/register":
                route.app = cors_middleware(register, ["POST", "OPTIONS"])
            if route.path == "/token":
                route.app = cors_middleware(token.handle, ["POST", "OPTIONS"])
            if route.path in ("/authorize", "/register", "/token", "/revoke"):
                route.app = RequestBodyLimitMiddleware(route.app, BODY_LIMIT)
        pair = Route(PAIR_PATH, self.pair, methods=["GET", "POST"])
        pair.app = RequestBodyLimitMiddleware(pair.app, BODY_LIMIT)
        routes.append(pair)
        return routes

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self.state.connect() as db:
            row = db.execute("""
                SELECT metadata FROM clients WHERE id = ? AND resource = ?
                AND (pending_until IS NULL OR pending_until > ?)
            """, (client_id, self.resource, time.time())).fetchone()
        return OAuthClientInformationFull.model_validate_json(row[0]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        redirects = client_info.redirect_uris or []
        if not 1 <= len(redirects) <= 6 or any(
            not _valid_callback(str(uri)) for uri in redirects
        ):
            raise RegistrationError("invalid_redirect_uri", "Use registered Gemini callback addresses")
        if (
            client_info.token_endpoint_auth_method not in ("client_secret_post", "client_secret_basic")
            or set(client_info.response_types) != {"code"}
            or not set(client_info.grant_types) <= {"authorization_code", "refresh_token"}
        ):
            raise RegistrationError("invalid_client_metadata", "Unsupported OAuth client configuration")

        now = time.time()
        with self.state.connect(write=True) as db:
            db.execute("DELETE FROM clients WHERE pending_until <= ?", (now,))
            db.execute("DELETE FROM credentials WHERE expires <= ?", (now,))
            pending, recent = db.execute("""
                SELECT count(pending_until), count(CASE WHEN registered > ? THEN 1 END) FROM clients
            """, (now - 60,)).fetchone()
            allowed = pending < MAX_UNPAIRED_CLIENTS and recent < REGISTRATIONS_PER_MINUTE
            if allowed:
                db.execute("INSERT INTO clients VALUES (?, ?, ?, ?, ?)", (
                    client_info.client_id, self.resource, client_info.model_dump_json(), now, now + UNPAIRED_CLIENT_TTL,
                ))
        if not allowed:
            raise RegistrationError("invalid_client_metadata", "Registration busy; retry later")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource not in (None, self.resource):
            raise AuthorizeError("invalid_target", "Unknown MCP resource")
        if not OPAQUE_CODE.fullmatch(params.code_challenge) or len(params.state or "") > 2048:
            raise AuthorizeError("invalid_request", "Invalid PKCE challenge or OAuth state")
        pending = secrets.token_urlsafe(32)
        now = time.time()
        with self.state.connect(write=True) as db:
            db.execute("DELETE FROM credentials WHERE expires <= ?", (now,))
            count = db.execute("""
                SELECT count(*) FROM credentials WHERE client_id = ? AND kind = 'pending'
            """, (client.client_id,)).fetchone()[0]
            if count < 8:
                db.execute("""
                    INSERT INTO credentials
                    SELECT ?, 'pending', id, ?, ? FROM clients WHERE id = ? AND resource = ?
                """, (_digest(pending), now + PAIR_TTL, params.model_dump_json(), client.client_id, self.resource))
        if count >= 8:
            raise AuthorizeError("temporarily_unavailable", "Too many pending authorizations")
        return self.origin + PAIR_PATH + "?" + urlencode({"request": pending})

    def _credential(
        self, db: sqlite3.Connection, kind: str, value: str, *, client_id: str | None = None,
    ) -> tuple[str, float, str] | None:
        if not OPAQUE_CODE.fullmatch(value):
            return None
        row = db.execute("""
            SELECT c.id, t.expires, t.data FROM credentials t
            JOIN clients c ON t.client_id = c.id WHERE t.key = ? AND t.kind = ?
            AND t.expires > ? AND c.resource = ? AND (c.pending_until IS NULL OR c.pending_until > ?)
        """, (_digest(value), kind, time.time(), self.resource, time.time())).fetchone()
        if row is None or (client_id is not None and row[0] != client_id):
            return None
        return str(row[0]), float(row[1]), str(row[2])

    def _pair_page(self, pending: str, *, invalid: bool = False) -> HTMLResponse:
        if not OPAQUE_CODE.fullmatch(pending):
            return HTMLResponse("This Gemini pairing request has expired.", 400, headers=BROWSER_HEADERS)
        error = "<p>The pairing code was invalid or expired. Try a fresh code.</p>" if invalid else ""
        return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect Gemini to this Windows desktop</title></head>
<body><main>
<h1>Connect Gemini to this Windows desktop</h1>
<p>Continue only if you just started adding this app in Gemini. This grants access to the enabled desktop tools.</p>
{error}
<form method="post" action="{PAIR_PATH}">
<input type="hidden" name="request" value="{pending}">
<label>One-time pairing code <input type="password" name="pairing_code" autocomplete="off" required></label>
<button type="submit">Connect Gemini</button>
</form></main></body></html>""", status_code=400 if invalid else 200, headers=BROWSER_HEADERS)

    async def pair(self, request: Request) -> Response:
        if request.method in ("GET", "HEAD"):
            request_id = request.query_params.get("request", "")
            with self.state.connect() as db:
                if self._credential(db, "pending", request_id) is None:
                    return self._pair_page("")
            return self._pair_page(request_id)
        if request.headers.get("origin") not in (None, self.origin):
            return HTMLResponse("Invalid pairing request.", 403, headers=BROWSER_HEADERS)
        form = await request.form(max_files=0, max_fields=4)
        pending, code = form.get("request"), form.get("pairing_code")
        if not isinstance(pending, str) or not isinstance(code, str):
            return self._pair_page("")
        code = code.strip()
        if len(code) != 32:
            return self._pair_page(pending, invalid=True)
        now = time.time()
        with self.state.connect(write=True) as db:
            row = self._credential(db, "pending", pending)
            if row is None:
                return self._pair_page("")
            approved = db.execute("SELECT digest FROM pairing WHERE id = 1 AND expires > ?", (now,)).fetchone()
            if not approved or not secrets.compare_digest(approved[0], _digest(code)):
                return self._pair_page(pending, invalid=True)
            client_id, _, data = row
            params = AuthorizationParams.model_validate_json(data)
            authorization_code = secrets.token_urlsafe(32)
            db.execute("DELETE FROM pairing WHERE id = 1")
            db.execute("DELETE FROM credentials WHERE key = ?", (_digest(pending),))
            db.execute("INSERT INTO credentials VALUES (?, 'code', ?, ?, ?)", (
                _digest(authorization_code), client_id, now + CODE_TTL, data,
            ))
        return RedirectResponse(construct_redirect_uri(
            str(params.redirect_uri), code=authorization_code, state=params.state, iss=str(self.issuer_url),
        ), status_code=303, headers={**BROWSER_HEADERS, "Referrer-Policy": "no-referrer"})

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> AuthorizationCode | None:
        with self.state.connect() as db:
            row = self._credential(db, "code", authorization_code, client_id=client.client_id)
        if row is None:
            return None
        client_id, expires, data = row
        params = AuthorizationParams.model_validate_json(data)
        return AuthorizationCode(
            code=authorization_code, client_id=client_id, expires_at=expires, scopes=params.scopes or SCOPES,
            code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=self.resource,
        )

    def _issue_access(
        self, db: sqlite3.Connection, client_id: str, scopes: list[str], refresh: str | None,
    ) -> OAuthToken:
        now = int(time.time())
        access = secrets.token_urlsafe(32)
        db.execute("DELETE FROM credentials WHERE client_id = ? AND expires <= ?", (client_id, now))
        db.execute("""
            DELETE FROM credentials WHERE key IN (
                SELECT key FROM credentials WHERE client_id = ? AND kind = 'access'
                ORDER BY expires DESC, rowid DESC LIMIT -1 OFFSET 7
            )
        """, (client_id,))
        db.execute("INSERT INTO credentials VALUES (?, 'access', ?, ?, ?)", (
            _digest(access), client_id, now + ACCESS_TTL, " ".join(scopes),
        ))
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh, scope=" ".join(scopes))

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        with self.state.connect(write=True) as db:
            row = self._credential(db, "code", authorization_code.code, client_id=client.client_id)
            if row is not None:
                client_id = row[0]
                db.execute("DELETE FROM credentials WHERE client_id = ?", (client_id,))
                db.execute("UPDATE clients SET pending_until = NULL WHERE id = ?", (client_id,))
                refresh = None
                if "refresh_token" in client.grant_types:
                    refresh = secrets.token_urlsafe(32)
                    db.execute("INSERT INTO credentials VALUES (?, 'refresh', ?, ?, ?)", (
                        _digest(refresh), client_id, time.time() + REFRESH_TTL, " ".join(authorization_code.scopes),
                    ))
                return self._issue_access(db, client_id, authorization_code.scopes, refresh)
        raise TokenError("invalid_grant", "Authorization code has expired or was used")

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        with self.state.connect() as db:
            row = self._credential(db, "refresh", refresh_token, client_id=client.client_id)
        if row is None:
            return None
        client_id, expires, scope = row
        return RefreshToken(token=refresh_token, client_id=client_id, expires_at=int(expires), scopes=scope.split(),
                            resource=self.resource)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        with self.state.connect(write=True) as db:
            row = self._credential(db, "refresh", refresh_token.token, client_id=client.client_id)
            if row is not None:
                db.execute("UPDATE credentials SET expires = ? WHERE key = ?",
                           (time.time() + REFRESH_TTL, _digest(refresh_token.token)))
                return self._issue_access(db, row[0], scopes, refresh_token.token)
        raise TokenError("invalid_grant", "Refresh token has expired or was revoked")

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self.state.connect() as db:
            row = self._credential(db, "access", token)
        if row is None:
            return None
        client_id, expires, scope = row
        return AccessToken(token=token, client_id=client_id, expires_at=int(expires), scopes=scope.split(),
                           resource=self.resource)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        kind = "access" if isinstance(token, AccessToken) else "refresh"
        with self.state.connect(write=True) as db:
            row = self._credential(db, kind, token.token, client_id=token.client_id)
            if row is not None:
                db.execute("DELETE FROM credentials WHERE client_id = ?", (token.client_id,))
                db.execute("UPDATE clients SET pending_until = ? WHERE id = ?",
                           (time.time() + UNPAIRED_CLIENT_TTL, token.client_id))

