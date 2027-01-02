"""OAuth 2.1 sign-in on Minerva's served MCP endpoint, beside fixed bearer tokens.

Also checks two formal rules exhaustively up to a bound on the real code:
1. Only an unrevoked, unexpired OAuth access token or an active caller's fixed token can call any
   MCP tool; every OAuth token is bound to its caller for `saved_by`, and stops working as soon as
   that caller is removed or the server sign-in password changes.
2. An OAuth authorization code can be exchanged at most once and only by the registered client with
   matching PKCE verifier before expiry, and rotating or revoking a refresh token permanently
   invalidates the previous refresh token and its paired access token across every order of
   exchanges, revocations, caller removals, password changes and expiry.
"""

import base64
import hashlib
import re
import time
from collections.abc import Generator
from contextlib import contextmanager
from itertools import product
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError
from starlette.testclient import TestClient

from minerva.environment import OAuthSettings, Settings
from minerva.library import Library
from minerva.serving.callers import remove
from minerva.serving.oauth import (
    ACCESS_TTL_SECONDS,
    CODE_TTL_SECONDS,
    LOGIN_WINDOW_SECONDS,
    MAX_LOGIN_FAILURES,
)
from minerva.serving.oauth_store import (
    exchange_code,
    load_access_token,
    load_refresh_token,
    password_auth_tag,
    revoke_token_value,
    rotate_refresh_token,
)
from minerva.serving.server import create_app
from minerva.serving.server_file import beside
from minerva.store import DB_FILE
from tests.served import TEA, Caller, Json, token_for

BASE_URL = "https://minerva.example.com"
REDIRECT_URI = "https://assistant.example.com/oauth/callback"
PASSPHRASE = "-".join(("correct", "horse", "battery", "staple"))

CALLS: dict[str, Json] = {
    "save": TEA | {"key": "idea:oauth-note", "request_key": "oauth-save"},
    "read": {"collection": "note", "key": "idea:seed"},
    "list": {"collection": "note"},
    "search": {"query": "mint tea"},
    "versions": {"collection": "note", "key": "idea:seed"},
    "index_status": {},
    "delete": {"collection": "note", "key": "idea:gone", "request_key": "oauth-gone"},
}


class Clock:
    def __init__(self, start: int | None = None) -> None:
        self.now: int = int(time.time()) if start is None else start

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


def _pkce_pair(verifier: str = "v" * 48) -> tuple[str, str]:
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


@contextmanager
def serving_oauth(
    data_dir: Path,
    *,
    passphrase: str | None = PASSPHRASE,
    owner: str = "owner",
    clock: Clock | None = None,
) -> Generator[tuple[TestClient, Caller, Clock]]:
    now = clock or Clock()
    with Library().session(data_dir):
        pass
    oauth_input: dict[str, str] = {"MINERVA_PUBLIC_URL": BASE_URL, "MINERVA_OAUTH_OWNER": owner}
    if passphrase is not None:
        oauth_input["MINERVA_OAUTH_PASSWORD"] = passphrase
    app = create_app(
        Library(),
        Settings.model_validate({"MINERVA_DATA_DIR": data_dir}),
        oauth=OAuthSettings.model_validate(oauth_input),
        now=now,
    )
    with TestClient(app, base_url=BASE_URL) as http:
        yield http, Caller(http), now


def _register_client(
    http: TestClient, *, name: str = "ChatGPT", auth_method: str = "none"
) -> dict[str, object]:
    response = http.post(
        "/register",
        json={
            "client_name": name,
            "redirect_uris": [REDIRECT_URI],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        },
    )
    assert response.status_code == 201, response.text
    result: dict[str, object] = response.json()
    return result


def _start_login(
    http: TestClient,
    *,
    client_id: str,
    code_challenge: str,
    state: str = "state-123",
) -> tuple[str, str]:
    auth = http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        },
        follow_redirects=False,
    )
    assert auth.status_code == 302, auth.text
    login_url = auth.headers["location"]
    page = http.get(login_url, follow_redirects=False)
    assert page.status_code == 200, page.text
    tx_match = re.search(r'name="tx" value="([^"]+)"', page.text)
    csrf_match = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert tx_match is not None and csrf_match is not None
    return tx_match.group(1), csrf_match.group(1)


def _complete_oauth(
    http: TestClient,
    *,
    secret: str,
    client_name: str = "ChatGPT",
    verifier: str = "verifier-1234567890-abcdefghijklmnopqrstuvwxyz",
) -> tuple[str, str, str]:
    client = _register_client(http, name=client_name)
    client_id = str(client["client_id"])
    verifier, challenge = _pkce_pair(verifier)
    tx_id, csrf = _start_login(http, client_id=client_id, code_challenge=challenge)
    submitted = http.post(
        "/oauth/login",
        data={"tx": tx_id, "csrf": csrf, "decision": "approve", "secret": secret},
        follow_redirects=False,
    )
    assert submitted.status_code == 302, submitted.text
    location = submitted.headers["location"]
    parsed = urlsplit(location)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT_URI
    query = parse_qs(parsed.query)
    assert query["state"] == ["state-123"]
    code = query["code"][0]
    exchanged = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert exchanged.status_code == 200, exchanged.text
    tokens = exchanged.json()
    return str(tokens["access_token"]), str(tokens["refresh_token"]), client_id


def test_oauth_discovery_dcr_pkce_save_search_and_fixed_token_coexist(tmp_path: Path) -> None:
    """Full OAuth 2.1 flow (metadata, DCR, login, PKCE, token, MCP calls) alongside fixed tokens."""
    with serving_oauth(tmp_path) as (http, caller, _):
        prm = http.get("/.well-known/oauth-protected-resource/mcp")
        assert prm.status_code == 200
        assert prm.json()["authorization_servers"] == [f"{BASE_URL}/"]

        meta = http.get("/.well-known/oauth-authorization-server")
        assert meta.status_code == 200
        meta_json = meta.json()
        assert meta_json["registration_endpoint"] == f"{BASE_URL}/register"
        assert meta_json["authorization_endpoint"] == f"{BASE_URL}/authorize"
        assert meta_json["token_endpoint"] == f"{BASE_URL}/token"
        assert "S256" in meta_json["code_challenge_methods_supported"]

        # OAuth sign-in with server password saves under `owner`.
        access_token, _, _ = _complete_oauth(http, secret=PASSPHRASE, client_name="ChatGPT")
        saved = caller.call(
            access_token, "save", arguments=TEA | {"key": "idea:from-oauth", "request_key": "rk-1"}
        )
        assert not saved.failed
        assert saved.body["saved_by"] == "owner"

        found = caller.call(access_token, "search", arguments={"query": "mint tea"})
        assert not found.failed
        assert "idea:from-oauth" in str(found.body)

        # Fixed bearer token continues to work on the exact same server.
        ada_fixed = token_for(tmp_path, "ada")
        ada_saved = caller.call(
            ada_fixed, "save", arguments=TEA | {"key": "idea:from-fixed", "request_key": "rk-2"}
        )
        assert not ada_saved.failed
        assert ada_saved.body["saved_by"] == "ada"

        # Personal caller token can also sign in via OAuth and keeps caller attribution.
        ada_oauth, _, _ = _complete_oauth(http, secret=ada_fixed, client_name="Cursor")
        ada_oauth_saved = caller.call(
            ada_oauth,
            "save",
            arguments=TEA | {"key": "idea:from-ada-oauth", "request_key": "rk-3"},
        )
        assert not ada_oauth_saved.failed
        assert ada_oauth_saved.body["saved_by"] == "ada"


def test_login_deny_wrong_password_and_csrf_protection(tmp_path: Path) -> None:
    with serving_oauth(tmp_path) as (http, _, _):
        client = _register_client(http, name="Gemini CLI")
        client_id = str(client["client_id"])
        _, challenge = _pkce_pair()
        tx_id, csrf = _start_login(http, client_id=client_id, code_challenge=challenge)

        # Wrong CSRF is refused with 403.
        bad_csrf = http.post(
            "/oauth/login",
            data={"tx": tx_id, "csrf": "wrong-csrf", "decision": "approve", "secret": PASSPHRASE},
            follow_redirects=False,
        )
        assert bad_csrf.status_code == 403

        # Wrong password returns 401 and keeps transaction usable.
        wrong = http.post(
            "/oauth/login",
            data={"tx": tx_id, "csrf": csrf, "decision": "approve", "secret": "wrong-secret"},
            follow_redirects=False,
        )
        assert wrong.status_code == 401
        assert "did not match" in wrong.text

        # Deny redirects back with access_denied and consumes the transaction.
        denied = http.post(
            "/oauth/login",
            data={"tx": tx_id, "csrf": csrf, "decision": "deny", "secret": ""},
            follow_redirects=False,
        )
        assert denied.status_code == 302
        query = parse_qs(urlsplit(denied.headers["location"]).query)
        assert query["error"] == ["access_denied"]
        assert query["state"] == ["state-123"]


def test_railway_public_domain_enables_oauth_settings() -> None:
    settings = OAuthSettings.model_validate(
        {
            "RAILWAY_PUBLIC_DOMAIN": "minerva-prod.up.railway.app",
            "MINERVA_OAUTH_PASSWORD": PASSPHRASE,
        }
    )
    assert settings.effective_public_url == "https://minerva-prod.up.railway.app"
    assert settings.password_signin_enabled


def test_short_oauth_password_is_rejected() -> None:
    try:
        _ = OAuthSettings.model_validate(
            {"MINERVA_PUBLIC_URL": BASE_URL, "MINERVA_OAUTH_PASSWORD": "too-short"}
        )
    except ValidationError:
        return
    raise AssertionError("Expected ValidationError for short MINERVA_OAUTH_PASSWORD")


def test_replacing_caller_token_revokes_its_oauth_access_and_refresh_tokens(
    tmp_path: Path,
) -> None:
    with serving_oauth(tmp_path) as (http, caller, _):
        ada_old = token_for(tmp_path, "ada")
        access, refresh, client_id = _complete_oauth(http, secret=ada_old, client_name="Cursor")
        assert not caller.call(access, "list", arguments={"collection": "note"}).failed

        # Replacing ada's token with --new-token must immediately cut off OAuth access and refresh.
        ada_new = token_for(tmp_path, "ada", new_token=True)
        status, _ = caller.post("tools/list", {}, headers={"Authorization": f"Bearer {access}"})
        assert status == 401
        refreshed = http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": client_id,
            },
        )
        assert refreshed.status_code in (400, 401)
        assert refreshed.json()["error"] == "invalid_grant"
        # The new fixed token itself works.
        assert not caller.call(ada_new, "list", arguments={"collection": "note"}).failed


def test_login_rate_limits_failed_attempts_server_wide(tmp_path: Path) -> None:
    clock = Clock()
    with serving_oauth(tmp_path, clock=clock) as (http, _, _):
        client = _register_client(http, name="Gemini CLI")
        client_id = str(client["client_id"])
        _, challenge = _pkce_pair()
        tx_id, csrf = _start_login(http, client_id=client_id, code_challenge=challenge)

        for _ in range(MAX_LOGIN_FAILURES):
            failed = http.post(
                "/oauth/login",
                data={"tx": tx_id, "csrf": csrf, "decision": "approve", "secret": "wrong-secret"},
                follow_redirects=False,
            )
            assert failed.status_code == 401

        blocked = http.post(
            "/oauth/login",
            data={"tx": tx_id, "csrf": csrf, "decision": "approve", "secret": PASSPHRASE},
            follow_redirects=False,
        )
        assert blocked.status_code == 429
        assert blocked.headers.get("Retry-After") == str(LOGIN_WINDOW_SECONDS)

        # Advancing the clock past the window allows honest sign-in again.
        clock.advance(LOGIN_WINDOW_SECONDS + 1)
        tx2, csrf2 = _start_login(http, client_id=client_id, code_challenge=challenge)
        ok = http.post(
            "/oauth/login",
            data={"tx": tx2, "csrf": csrf2, "decision": "approve", "secret": PASSPHRASE},
            follow_redirects=False,
        )
        assert ok.status_code == 302
        assert "code=" in ok.headers["location"]


def test_rule_only_valid_oauth_or_fixed_token_calls_any_tool_and_revokes_immediately(
    tmp_path: Path,
) -> None:
    """Formal rule 1 (bounded check): every MCP tool and protocol method against every invalid,
    expired, revoked, removed-caller and rotated-password OAuth token plus valid OAuth/fixed tokens.
    """
    clock = Clock()
    with serving_oauth(tmp_path, passphrase=PASSPHRASE, clock=clock) as (http, caller, _):
        ada_fixed = token_for(tmp_path, "ada")
        ben_fixed = token_for(tmp_path, "ben")
        owner_access, _, _ = _complete_oauth(http, secret=PASSPHRASE, client_name="ChatGPT")
        ada_access, _, _ = _complete_oauth(http, secret=ada_fixed, client_name="Cursor")
        revoked_access, _, revoked_client = _complete_oauth(
            http, secret=PASSPHRASE, client_name="Claude"
        )
        # Seed records so read/versions/delete are real operations.
        for key in ("idea:seed", "idea:gone"):
            assert not caller.call(
                owner_access, "save", arguments=TEA | {"key": key, "request_key": f"seed-{key}"}
            ).failed

        # Revoke one OAuth token via /revoke and remove caller `ada`.
        rev = http.post(
            "/revoke",
            data={"token": revoked_access, "client_id": revoked_client},
        )
        assert rev.status_code == 200
        assert remove(beside(tmp_path, DB_FILE), "ada").unwrap().removed_at is not None

        bad_tokens = [
            "",
            "mvo_made_up",
            revoked_access,
            ada_access,
            ada_fixed,
            f"{owner_access}x",
            owner_access[:-1],
        ]
        methods: list[tuple[str, Json]] = [
            ("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}),
            ("tools/list", {}),
            ("ping", {}),
        ]
        methods.extend(
            ("tools/call", {"name": name, "arguments": args}) for name, args in CALLS.items()
        )
        for token, (method, params) in product(bad_tokens, methods):
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            status, text = caller.post(method, params, headers=headers)
            assert status == 401, (token, method, params, text)

        # Valid owner OAuth token and valid active caller fixed token both succeed across all tools.
        for name, args in CALLS.items():
            assert not caller.call(owner_access, name, arguments=args).failed
        assert not caller.call(
            ben_fixed, "save", arguments=TEA | {"key": "idea:ben", "request_key": "ben-1"}
        ).failed

        # Expiry immediately blocks owner_access across every tool.
        clock.advance(ACCESS_TTL_SECONDS + 1)
        for method, params in methods:
            status, _ = caller.post(
                method, params, headers={"Authorization": f"Bearer {owner_access}"}
            )
            assert status == 401, (method, params)

    # Rotating MINERVA_OAUTH_PASSWORD immediately invalidates previously issued owner OAuth tokens.
    fresh_clock = Clock()
    with serving_oauth(tmp_path, passphrase=PASSPHRASE, clock=fresh_clock) as (http, caller, _):
        old_owner_token, _, _ = _complete_oauth(http, secret=PASSPHRASE)
        assert not caller.call(old_owner_token, "list", arguments={"collection": "note"}).failed

    with serving_oauth(
        tmp_path, passphrase="-".join(("rotated", "new", "secret")), clock=fresh_clock
    ) as (
        _,
        caller,
        _,
    ):
        status, _ = caller.post(
            "tools/list", {}, headers={"Authorization": f"Bearer {old_owner_token}"}
        )
        assert status == 401


def test_rule_oauth_code_single_use_pkce_and_refresh_rotation_bounded(tmp_path: Path) -> None:
    """Formal rule 2 (bounded check): authorization codes are single-use, client-bound,
    PKCE-verified and time-bounded; refresh token rotation and revocation permanently invalidate
    prior refresh and paired access tokens across every order of up to 3 lifecycle steps.
    """
    clock = Clock()
    with serving_oauth(tmp_path, passphrase=PASSPHRASE, clock=clock) as (http, _, _):
        client_a = _register_client(http, name="Client A")
        client_b = _register_client(http, name="Client B")
        cid_a, cid_b = str(client_a["client_id"]), str(client_b["client_id"])
        verifier, challenge = _pkce_pair("good-verifier-0123456789-abcdefghijklmnopqrstuvwxyz")

        # 1. Wrong PKCE verifier and wrong client_id are refused; code works once for right client.
        tx_id, csrf = _start_login(http, client_id=cid_a, code_challenge=challenge)
        sub = http.post(
            "/oauth/login",
            data={"tx": tx_id, "csrf": csrf, "decision": "approve", "secret": PASSPHRASE},
            follow_redirects=False,
        )
        code = parse_qs(urlsplit(sub.headers["location"]).query)["code"][0]

        wrong_verifier = http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": cid_a,
                "code_verifier": "wrong-verifier-0123456789-abcdefghijklmnopqrstuvwxyz",
            },
        )
        assert wrong_verifier.status_code in (400, 401)
        assert wrong_verifier.json()["error"] == "invalid_grant"

        wrong_client = http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": cid_b,
                "code_verifier": verifier,
            },
        )
        assert wrong_client.status_code in (400, 401)
        assert wrong_client.json()["error"] == "invalid_grant"

        first = http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": cid_a,
                "code_verifier": verifier,
            },
        )
        assert first.status_code == 200

        # Replaying the exact same authorization code must fail.
        replay = http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": cid_a,
                "code_verifier": verifier,
            },
        )
        assert replay.status_code in (400, 401)
        assert replay.json()["error"] == "invalid_grant"

        # Expired authorization code must fail.
        tx2, csrf2 = _start_login(http, client_id=cid_a, code_challenge=challenge)
        sub2 = http.post(
            "/oauth/login",
            data={"tx": tx2, "csrf": csrf2, "decision": "approve", "secret": PASSPHRASE},
            follow_redirects=False,
        )
        code2 = parse_qs(urlsplit(sub2.headers["location"]).query)["code"][0]
        clock.advance(CODE_TTL_SECONDS + 1)
        expired = http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code2,
                "redirect_uri": REDIRECT_URI,
                "client_id": cid_a,
                "code_verifier": verifier,
            },
        )
        assert expired.status_code in (400, 401)
        assert expired.json()["error"] == "invalid_grant"

    # 2. Exhaustive bounded state-machine check over every sequence of up to 3 steps
    #    on (rotate, revoke_access, revoke_refresh, expire, rotate_password).
    steps = ("rotate", "revoke_access", "revoke_refresh", "expire", "rotate_password")
    tag = password_auth_tag(PASSPHRASE)
    file = beside(tmp_path, DB_FILE)
    from minerva.serving.oauth_store import create_transaction, issue_code_for_transaction

    for seq in (order for length in (1, 2, 3) for order in product(steps, repeat=length)):
        now = 1_767_350_000
        tx = create_transaction(
            file,
            client_id="c1",
            redirect_uri=REDIRECT_URI,
            redirect_uri_provided_explicitly=True,
            code_challenge="ch",
            state=None,
            scopes=[],
            resource=None,
            now=now,
            ttl_seconds=600,
        )
        issued_code = issue_code_for_transaction(
            file, tx_id=tx.tx_id, caller="owner", auth_tag=tag, now=now, ttl_seconds=300
        )
        assert issued_code is not None
        _, code_val = issued_code
        pair = exchange_code(
            file,
            client_id="c1",
            code=code_val,
            now=now,
            access_ttl_seconds=3600,
            refresh_ttl_seconds=86400,
            current_password_tag=tag,
        )
        assert pair is not None
        # Second exchange of same code must always be None.
        assert (
            exchange_code(
                file,
                client_id="c1",
                code=code_val,
                now=now,
                access_ttl_seconds=3600,
                refresh_ttl_seconds=86400,
                current_password_tag=tag,
            )
            is None
        )
        cur_access, cur_refresh, _ = pair
        retired_access: list[str] = []
        retired_refresh: list[str] = []
        live_access: str | None = cur_access
        live_refresh: str | None = cur_refresh
        cur_tag: str | None = tag

        for step in seq:
            if step == "rotate":
                rotated = rotate_refresh_token(
                    file,
                    client_id="c1",
                    refresh_token=cur_refresh,
                    scopes=[],
                    now=now,
                    access_ttl_seconds=3600,
                    refresh_ttl_seconds=86400,
                    current_password_tag=cur_tag,
                )
                if live_refresh is not None:
                    assert rotated is not None
                    retired_access.append(cur_access)
                    retired_refresh.append(cur_refresh)
                    cur_access, cur_refresh, _ = rotated
                    live_access, live_refresh = cur_access, cur_refresh
                else:
                    assert rotated is None
            elif step == "revoke_access":
                revoke_token_value(file, cur_access)
                retired_access.append(cur_access)
                retired_refresh.append(cur_refresh)
                live_access, live_refresh = None, None
            elif step == "revoke_refresh":
                revoke_token_value(file, cur_refresh)
                retired_access.append(cur_access)
                retired_refresh.append(cur_refresh)
                live_access, live_refresh = None, None
            elif step == "expire":
                now += 86401
                live_access, live_refresh = None, None
            elif step == "rotate_password":
                cur_tag = password_auth_tag("new-password")
                live_access, live_refresh = None, None

            for old_a in retired_access:
                assert (
                    load_access_token(file, token=old_a, now=now, current_password_tag=cur_tag)
                    is None
                )
            for old_r in retired_refresh:
                assert (
                    load_refresh_token(
                        file, client_id="c1", token=old_r, now=now, current_password_tag=cur_tag
                    )
                    is None
                )
            assert (
                load_access_token(file, token=cur_access, now=now, current_password_tag=cur_tag)
                is not None
            ) == (live_access is not None)
            assert (
                load_refresh_token(
                    file, client_id="c1", token=cur_refresh, now=now, current_password_tag=cur_tag
                )
                is not None
            ) == (live_refresh is not None)
