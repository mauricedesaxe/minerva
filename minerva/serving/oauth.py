"""Built-in OAuth 2.1 authorization server for Minerva's served MCP endpoint.

Allows AI assistants that require OAuth 2.1 with Dynamic Client Registration and PKCE (such as
ChatGPT, Gemini, Cursor and Claude) to connect with one click and no external identity provider.
Users sign in with either the server password (`MINERVA_OAUTH_PASSWORD`) or their personal Minerva
caller token (`lzl_...`).
"""

import hmac
import html
import logging
import time
from collections.abc import Callable
from typing import override
from urllib.parse import urlencode, urlsplit

from anyio import to_thread
from fastmcp.server.auth.auth import AccessToken, OAuthProvider
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from minerva.serving import oauth_store
from minerva.serving.callers import holder
from minerva.serving.server_file import ServerFile
from minerva.store_errors import StoreUnavailable

_LOG = logging.getLogger(__name__)
TX_TTL_SECONDS = 10 * 60
CODE_TTL_SECONDS = 5 * 60
ACCESS_TTL_SECONDS = 60 * 60
REFRESH_TTL_SECONDS = 30 * 24 * 60 * 60
MAX_LOGIN_FAILURES = 10
LOGIN_WINDOW_SECONDS = 5 * 60
_CSRF_COOKIE = "minerva_oauth_csrf"
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}


class MinervaOAuthProvider(OAuthProvider):
    """Self-contained OAuth 2.1 provider backed by `library.server.sqlite3`."""

    def __init__(
        self,
        file: ServerFile,
        *,
        base_url: str,
        password: str | None = None,
        owner: str = "owner",
        now: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self._file: ServerFile = file
        self._password: str | None = password
        self._password_tag: str | None = (
            None if password is None else oauth_store.password_auth_tag(password)
        )
        self._owner: str = owner
        self._now: Callable[[], int] = now

    @override
    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        return [
            *super().get_routes(mcp_path),
            Route("/oauth/login", endpoint=self._handle_login, methods=["GET", "POST"]),
        ]

    @override
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        try:
            return await to_thread.run_sync(oauth_store.get_client, self._file, client_id)
        except StoreUnavailable:
            _LOG.exception("OAuth client lookup failed.")
            return None

    @override
    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await to_thread.run_sync(
            lambda: oauth_store.save_client(self._file, client_info, now=self._now())
        )

    @override
    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if client.client_id is None:
            raise AuthorizeError(error="unauthorized_client", error_description="Unknown client.")
        tx = await to_thread.run_sync(
            lambda: oauth_store.create_transaction(
                self._file,
                client_id=client.client_id or "",
                redirect_uri=str(params.redirect_uri),
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                code_challenge=params.code_challenge,
                state=params.state,
                scopes=list(params.scopes or []),
                resource=params.resource,
                now=self._now(),
                ttl_seconds=TX_TTL_SECONDS,
            )
        )
        root = str(self.base_url).rstrip("/")
        return f"{root}/oauth/login?{urlencode({'tx': tx.tx_id})}"

    @override
    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        if client.client_id is None:
            return None
        try:
            stored = await to_thread.run_sync(
                lambda: oauth_store.load_code(
                    self._file,
                    client_id=client.client_id or "",
                    code=authorization_code,
                    now=self._now(),
                )
            )
        except StoreUnavailable:
            _LOG.exception("OAuth authorization code lookup failed.")
            return None
        if stored is None:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=stored.scopes,
            expires_at=float(stored.expires_at),
            client_id=stored.client_id,
            code_challenge=stored.code_challenge,
            redirect_uri=AnyUrl(stored.redirect_uri),
            redirect_uri_provided_explicitly=stored.redirect_uri_provided_explicitly,
            resource=stored.resource,
            subject=stored.caller,
        )

    @override
    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if client.client_id is None:
            raise TokenError(error="invalid_grant", error_description="Unknown client.")
        issued = await to_thread.run_sync(
            lambda: oauth_store.exchange_code(
                self._file,
                client_id=client.client_id or "",
                code=authorization_code.code,
                now=self._now(),
                access_ttl_seconds=ACCESS_TTL_SECONDS,
                refresh_ttl_seconds=REFRESH_TTL_SECONDS,
                current_password_tag=self._password_tag,
            )
        )
        if issued is None:
            raise TokenError(
                error="invalid_grant",
                error_description="Authorization code is invalid, expired, or already used.",
            )
        access_token, refresh_token, scopes = issued
        return OAuthToken(
            access_token=access_token,
            expires_in=ACCESS_TTL_SECONDS,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_token,
        )

    @override
    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        if client.client_id is None:
            return None
        try:
            stored = await to_thread.run_sync(
                lambda: oauth_store.load_refresh_token(
                    self._file,
                    client_id=client.client_id or "",
                    token=refresh_token,
                    now=self._now(),
                    current_password_tag=self._password_tag,
                )
            )
        except StoreUnavailable:
            _LOG.exception("OAuth refresh token lookup failed.")
            return None
        if stored is None:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=stored.client_id,
            scopes=stored.scopes,
            expires_at=stored.expires_at,
            resource=stored.resource,
            subject=stored.caller,
        )

    @override
    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if client.client_id is None:
            raise TokenError(error="invalid_grant", error_description="Unknown client.")
        rotated = await to_thread.run_sync(
            lambda: oauth_store.rotate_refresh_token(
                self._file,
                client_id=client.client_id or "",
                refresh_token=refresh_token.token,
                scopes=scopes,
                now=self._now(),
                access_ttl_seconds=ACCESS_TTL_SECONDS,
                refresh_ttl_seconds=REFRESH_TTL_SECONDS,
                current_password_tag=self._password_tag,
            )
        )
        if rotated is None:
            raise TokenError(
                error="invalid_grant",
                error_description="Refresh token is invalid, expired, or revoked.",
            )
        access_token, new_refresh, granted_scopes = rotated
        return OAuthToken(
            access_token=access_token,
            expires_in=ACCESS_TTL_SECONDS,
            scope=" ".join(granted_scopes) if granted_scopes else None,
            refresh_token=new_refresh,
        )

    @override
    async def load_access_token(self, token: str) -> AccessToken | None:
        try:
            stored = await to_thread.run_sync(
                lambda: oauth_store.load_access_token(
                    self._file,
                    token=token,
                    now=self._now(),
                    current_password_tag=self._password_tag,
                )
            )
        except StoreUnavailable:
            _LOG.exception("OAuth access token lookup failed, so the call was refused.")
            return None
        if stored is None:
            return None
        return AccessToken(
            token=token,
            client_id=stored.client_id,
            scopes=stored.scopes,
            expires_at=stored.expires_at,
            resource=stored.resource,
            subject=stored.caller,
            claims={"caller": stored.caller},
        )

    @override
    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        await to_thread.run_sync(oauth_store.revoke_token_value, self._file, token.token)

    async def _handle_login(self, request: Request) -> Response:
        if request.method == "GET":
            return await self._show_login(request)
        return await self._submit_login(request)

    async def _show_login(self, request: Request) -> Response:
        tx_id = request.query_params.get("tx", "").strip()
        if not tx_id:
            return _error_page("Missing sign-in request. Start the connection from your assistant.")
        tx = await to_thread.run_sync(
            lambda: oauth_store.get_transaction(self._file, tx_id, now=self._now())
        )
        if tx is None:
            return _error_page(
                "This sign-in link has expired. Start the connection again from your assistant."
            )
        client = await self.get_client(tx.client_id)
        response = _login_page(
            tx=tx,
            client_label=_client_label(client, tx.redirect_uri),
            redirect_host=urlsplit(tx.redirect_uri).netloc or tx.redirect_uri,
            error=None,
            status_code=200,
        )
        response.set_cookie(
            _CSRF_COOKIE,
            tx.csrf_token,
            max_age=TX_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=str(self.base_url).startswith("https://"),
            path="/oauth/login",
        )
        return response

    async def _submit_login(self, request: Request) -> Response:
        form = await request.form()
        tx_id = str(form.get("tx", "")).strip()
        csrf = str(form.get("csrf", "")).strip()
        decision = str(form.get("decision", "approve")).strip()
        secret = str(form.get("secret", "")).strip()
        cookie_csrf = request.cookies.get(_CSRF_COOKIE, "")

        tx = await to_thread.run_sync(
            lambda: oauth_store.get_transaction(self._file, tx_id, now=self._now())
        )
        if tx is None:
            return _error_page(
                "This sign-in link has expired. Start the connection again from your assistant."
            )
        if not (
            hmac.compare_digest(csrf, tx.csrf_token)
            and hmac.compare_digest(cookie_csrf, tx.csrf_token)
        ):
            return _error_page("Sign-in check failed. Reload the page and try again.", status=403)

        if decision == "deny":
            await to_thread.run_sync(oauth_store.delete_transaction, self._file, tx.tx_id)
            denied = construct_redirect_uri(
                tx.redirect_uri,
                error="access_denied",
                error_description="Access denied by user.",
                state=tx.state,
            )
            return RedirectResponse(denied, status_code=302, headers=_SECURITY_HEADERS)

        recent_failures = await to_thread.run_sync(
            lambda: oauth_store.count_recent_login_failures(
                self._file, now=self._now(), window_seconds=LOGIN_WINDOW_SECONDS
            )
        )
        if recent_failures >= MAX_LOGIN_FAILURES:
            return _error_page(
                "Too many failed sign-in attempts. Wait a few minutes and try again.",
                status=429,
                extra_headers={"Retry-After": str(LOGIN_WINDOW_SECONDS)},
            )

        matched = await to_thread.run_sync(self._authenticate_secret, secret)
        if matched is None:
            _ = await to_thread.run_sync(
                lambda: oauth_store.record_login_failure(
                    self._file, now=self._now(), window_seconds=LOGIN_WINDOW_SECONDS
                )
            )
            client = await self.get_client(tx.client_id)
            return _login_page(
                tx=tx,
                client_label=_client_label(client, tx.redirect_uri),
                redirect_host=urlsplit(tx.redirect_uri).netloc or tx.redirect_uri,
                error="That password or token did not match. Try again.",
                status_code=401,
            )

        caller_name, auth_tag = matched
        issued = await to_thread.run_sync(
            lambda: oauth_store.issue_code_for_transaction(
                self._file,
                tx_id=tx.tx_id,
                caller=caller_name,
                auth_tag=auth_tag,
                now=self._now(),
                ttl_seconds=CODE_TTL_SECONDS,
            )
        )
        if issued is None:
            return _error_page(
                "This sign-in link was already used or expired. Start again from your assistant."
            )
        consumed_tx, code = issued
        callback = construct_redirect_uri(
            consumed_tx.redirect_uri, code=code, state=consumed_tx.state
        )
        return RedirectResponse(callback, status_code=302, headers=_SECURITY_HEADERS)

    def _authenticate_secret(self, secret: str) -> tuple[str, str] | None:
        if not secret:
            return None
        try:
            caller_name = holder(self._file, secret)
        except StoreUnavailable:
            _LOG.exception("Caller lookup failed during OAuth sign-in.")
            return None
        if caller_name is not None:
            return caller_name, oauth_store.caller_auth_tag(secret)
        if (
            self._password is not None
            and self._password_tag is not None
            and hmac.compare_digest(secret, self._password)
        ):
            if self._owner_was_removed():
                return None
            return self._owner, self._password_tag
        return None

    def _owner_was_removed(self) -> bool:
        try:
            with self._file.read() as rows:
                if rows is None:
                    return False
                found = rows.execute(
                    "SELECT removed_at FROM callers WHERE name = ?", (self._owner,)
                ).fetchone()
                return found is not None and found[0] is not None
        except StoreUnavailable:
            return True


def _client_label(client: OAuthClientInformationFull | None, redirect_uri: str) -> str:
    if client is not None and client.client_name:
        return client.client_name
    return urlsplit(redirect_uri).netloc or "An AI assistant"


def _error_page(
    message: str, *, status: int = 400, extra_headers: dict[str, str] | None = None
) -> HTMLResponse:
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Minerva sign-in</title>
<style>body{{font-family:system-ui,-apple-system,sans-serif;background:#f7f7f5;color:#1c1917;display:grid;place-items:center;min-height:100vh;margin:0;padding:24px}}
main{{background:#fff;border:1px solid #e7e5e4;border-radius:12px;max-width:420px;width:100%;padding:28px}}
h1{{margin:0 0 12px;font-size:20px}}p{{margin:0;color:#57534e;line-height:1.5}}</style></head>
<body><main><h1>Could not sign in</h1><p>{html.escape(message)}</p></main></body></html>"""
    headers = {**_SECURITY_HEADERS, **(extra_headers or {})}
    return HTMLResponse(body, status_code=status, headers=headers)


def _login_page(
    *,
    tx: oauth_store.LoginTransaction,
    client_label: str,
    redirect_host: str,
    error: str | None,
    status_code: int,
) -> HTMLResponse:
    error_html = (
        f'<p class="err" role="alert">{html.escape(error)}</p>' if error is not None else ""
    )
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in to Minerva</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;background:#f7f7f5;color:#1c1917;display:grid;place-items:center;min-height:100vh;margin:0;padding:24px}}
main{{background:#fff;border:1px solid #e7e5e4;border-radius:12px;max-width:420px;width:100%;padding:28px;box-sizing:border-box}}
h1{{margin:0 0 8px;font-size:20px}}
p{{margin:0 0 16px;color:#57534e;line-height:1.5;font-size:14px}}
label{{display:block;font-size:13px;font-weight:600;margin-bottom:6px}}
input[type=password]{{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #d6d3d1;border-radius:8px;font-size:15px;margin-bottom:16px}}
.actions{{display:flex;gap:10px}}
button{{flex:1;padding:10px 14px;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer;border:1px solid transparent}}
.approve{{background:#1c1917;color:#fff}}
.deny{{background:#fff;color:#44403c;border-color:#d6d3d1}}
.err{{background:#fef2f2;color:#991b1b;border:1px solid #fecaca;border-radius:8px;padding:10px 12px;margin-bottom:16px}}
.host{{font-family:ui-monospace,SFMono-Regular,monospace;font-size:12px;color:#78716c}}
</style></head>
<body><main>
<h1>Connect {html.escape(client_label)} to Minerva</h1>
<p>This grants access to read, search, save and delete records in this library. You will return to <span class="host">{html.escape(redirect_host)}</span>.</p>
{error_html}
<form method="post" action="/oauth/login">
<input type="hidden" name="tx" value="{html.escape(tx.tx_id)}">
<input type="hidden" name="csrf" value="{html.escape(tx.csrf_token)}">
<label for="secret">Server password or personal token</label>
<input id="secret" name="secret" type="password" autocomplete="current-password" autofocus>
<div class="actions">
<button class="approve" type="submit" name="decision" value="approve">Approve and connect</button>
<button class="deny" type="submit" name="decision" value="deny">Deny</button>
</div>
</form></main></body></html>"""
    return HTMLResponse(body, status_code=status_code, headers=_SECURITY_HEADERS)
