"""SQLite persistence for OAuth 2.1 clients, login transactions, authorization codes and tokens.

Every secret (authorization codes, access tokens and refresh tokens) is stored only as its SHA-256
hash. Lives in `library.server.sqlite3` beside callers and outside note backups, so restoring old
notes never resurrects a revoked OAuth token or removed caller.
"""

import hashlib
import hmac
import json
import secrets
import sqlite3
from dataclasses import dataclass

from mcp.shared.auth import OAuthClientInformationFull
from pydantic import TypeAdapter

from minerva.serving.server_file import ServerFile

_OAUTH_TABLE_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS oauth_clients (
        client_id TEXT PRIMARY KEY,
        client_json TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_transactions (
        tx_id TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        redirect_uri_provided_explicitly INTEGER NOT NULL,
        code_challenge TEXT NOT NULL,
        state TEXT,
        scopes_json TEXT NOT NULL,
        resource TEXT,
        csrf_token TEXT NOT NULL,
        expires_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_codes (
        code_sha256 TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        caller TEXT NOT NULL,
        auth_tag TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        redirect_uri_provided_explicitly INTEGER NOT NULL,
        code_challenge TEXT NOT NULL,
        scopes_json TEXT NOT NULL,
        resource TEXT,
        expires_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_access_tokens (
        token_sha256 TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        caller TEXT NOT NULL,
        auth_tag TEXT NOT NULL,
        scopes_json TEXT NOT NULL,
        resource TEXT,
        expires_at INTEGER NOT NULL,
        refresh_sha256 TEXT,
        revoked INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
        token_sha256 TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        caller TEXT NOT NULL,
        auth_tag TEXT NOT NULL,
        scopes_json TEXT NOT NULL,
        resource TEXT,
        expires_at INTEGER NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS oauth_login_failures (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        failed_at INTEGER NOT NULL
    )
    """,
)

_SCOPES: TypeAdapter[list[str]] = TypeAdapter(list[str])
_TX_ROW: TypeAdapter[tuple[str, str, str, int, str, str | None, str, str | None, str, int]] = (
    TypeAdapter(tuple[str, str, str, int, str, str | None, str, str | None, str, int])
)
_CODE_ROW: TypeAdapter[tuple[str, str, str, str, int, str, str, str | None, int]] = TypeAdapter(
    tuple[str, str, str, str, int, str, str, str | None, int]
)
_ACCESS_ROW: TypeAdapter[tuple[str, str, str, str, str | None, int, str | None, int]] = TypeAdapter(
    tuple[str, str, str, str, str | None, int, str | None, int]
)
_REFRESH_ROW: TypeAdapter[tuple[str, str, str, str, str | None, int, int]] = TypeAdapter(
    tuple[str, str, str, str, str | None, int, int]
)
_CALLER_ROW: TypeAdapter[tuple[str | None, str | None]] = TypeAdapter(tuple[str | None, str | None])


def password_auth_tag(password: str) -> str:
    return f"password:{hashlib.sha256(password.encode()).hexdigest()}"


def caller_auth_tag(token: str) -> str:
    return f"caller:{hashlib.sha256(token.encode()).hexdigest()}"


@dataclass(frozen=True)
class LoginTransaction:
    tx_id: str
    client_id: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    state: str | None
    scopes: list[str]
    resource: str | None
    csrf_token: str
    expires_at: int


@dataclass(frozen=True)
class StoredCode:
    client_id: str
    caller: str
    auth_tag: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    scopes: list[str]
    resource: str | None
    expires_at: int


@dataclass(frozen=True)
class StoredAccessToken:
    client_id: str
    caller: str
    auth_tag: str
    scopes: list[str]
    resource: str | None
    expires_at: int
    refresh_sha256: str | None
    revoked: bool


@dataclass(frozen=True)
class StoredRefreshToken:
    client_id: str
    caller: str
    auth_tag: str
    scopes: list[str]
    resource: str | None
    expires_at: int
    revoked: bool


def _ensure_tables(rows: sqlite3.Connection) -> None:
    for statement in _OAUTH_TABLE_STATEMENTS:
        _ = rows.execute(statement)


def _has_table(rows: sqlite3.Connection, table: str) -> bool:
    found = rows.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return found is not None


def caller_is_active(
    rows: sqlite3.Connection, *, caller: str, auth_tag: str, current_password_tag: str | None
) -> bool:
    """Whether the caller behind an OAuth token is still permitted to call."""
    found = rows.execute(
        "SELECT token_sha256, removed_at FROM callers WHERE name = ?", (caller,)
    ).fetchone()
    token_sha256: str | None = None
    if found is not None:
        token_sha256, removed_at = _CALLER_ROW.validate_python(found)
        if removed_at is not None:
            return False
    if auth_tag.startswith("caller:"):
        if token_sha256 is None:
            return False
        return hmac.compare_digest(auth_tag.removeprefix("caller:"), token_sha256)
    if current_password_tag is None:
        return False
    return hmac.compare_digest(auth_tag, current_password_tag)


def count_recent_login_failures(file: ServerFile, *, now: int, window_seconds: int) -> int:
    cutoff = now - window_seconds
    with file.read() as rows:
        if rows is None or not _has_table(rows, "oauth_login_failures"):
            return 0
        found = rows.execute(
            "SELECT COUNT(*) FROM oauth_login_failures WHERE failed_at > ?", (cutoff,)
        ).fetchone()
    return 0 if found is None else int(found[0])


def record_login_failure(file: ServerFile, *, now: int, window_seconds: int) -> int:
    cutoff = now - window_seconds
    with file.write() as rows:
        _ensure_tables(rows)
        _ = rows.execute("DELETE FROM oauth_login_failures WHERE failed_at <= ?", (cutoff,))
        _ = rows.execute("INSERT INTO oauth_login_failures (failed_at) VALUES (?)", (now,))
        found = rows.execute(
            "SELECT COUNT(*) FROM oauth_login_failures WHERE failed_at > ?", (cutoff,)
        ).fetchone()
    return 0 if found is None else int(found[0])


def get_client(file: ServerFile, client_id: str) -> OAuthClientInformationFull | None:
    with file.read() as rows:
        if rows is None or not _has_table(rows, "oauth_clients"):
            return None
        found = rows.execute(
            "SELECT client_json FROM oauth_clients WHERE client_id = ?", (client_id,)
        ).fetchone()
    if found is None:
        return None
    return OAuthClientInformationFull.model_validate_json(str(found[0]))


def save_client(file: ServerFile, client: OAuthClientInformationFull, *, now: int) -> None:
    if client.client_id is None:
        raise ValueError("client_id is required for client registration")
    with file.write() as rows:
        _ensure_tables(rows)
        _ = rows.execute(
            """
            INSERT INTO oauth_clients (client_id, client_json, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT (client_id) DO UPDATE SET client_json = excluded.client_json
            """,
            (client.client_id, client.model_dump_json(), now),
        )


def create_transaction(
    file: ServerFile,
    *,
    client_id: str,
    redirect_uri: str,
    redirect_uri_provided_explicitly: bool,
    code_challenge: str,
    state: str | None,
    scopes: list[str],
    resource: str | None,
    now: int,
    ttl_seconds: int,
) -> LoginTransaction:
    tx = LoginTransaction(
        tx_id=secrets.token_urlsafe(32),
        client_id=client_id,
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=redirect_uri_provided_explicitly,
        code_challenge=code_challenge,
        state=state,
        scopes=scopes,
        resource=resource,
        csrf_token=secrets.token_urlsafe(32),
        expires_at=now + ttl_seconds,
    )
    with file.write() as rows:
        _ensure_tables(rows)
        _ = rows.execute("DELETE FROM oauth_transactions WHERE expires_at <= ?", (now,))
        _ = rows.execute(
            """
            INSERT INTO oauth_transactions (
                tx_id, client_id, redirect_uri, redirect_uri_provided_explicitly,
                code_challenge, state, scopes_json, resource, csrf_token, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tx.tx_id,
                tx.client_id,
                tx.redirect_uri,
                1 if tx.redirect_uri_provided_explicitly else 0,
                tx.code_challenge,
                tx.state,
                json.dumps(tx.scopes),
                tx.resource,
                tx.csrf_token,
                tx.expires_at,
            ),
        )
    return tx


def get_transaction(file: ServerFile, tx_id: str, *, now: int) -> LoginTransaction | None:
    with file.read() as rows:
        if rows is None or not _has_table(rows, "oauth_transactions"):
            return None
        found = rows.execute(
            """
            SELECT tx_id, client_id, redirect_uri, redirect_uri_provided_explicitly,
                   code_challenge, state, scopes_json, resource, csrf_token, expires_at
            FROM oauth_transactions
            WHERE tx_id = ? AND expires_at > ?
            """,
            (tx_id, now),
        ).fetchone()
    if found is None:
        return None
    (
        tid,
        client_id,
        redirect_uri,
        explicit,
        code_challenge,
        state,
        scopes_json,
        resource,
        csrf_token,
        expires_at,
    ) = _TX_ROW.validate_python(found)
    return LoginTransaction(
        tx_id=tid,
        client_id=client_id,
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=bool(explicit),
        code_challenge=code_challenge,
        state=state,
        scopes=_SCOPES.validate_json(scopes_json),
        resource=resource,
        csrf_token=csrf_token,
        expires_at=expires_at,
    )


def delete_transaction(file: ServerFile, tx_id: str) -> None:
    with file.write() as rows:
        _ensure_tables(rows)
        _ = rows.execute("DELETE FROM oauth_transactions WHERE tx_id = ?", (tx_id,))


def issue_code_for_transaction(
    file: ServerFile,
    *,
    tx_id: str,
    caller: str,
    auth_tag: str,
    now: int,
    ttl_seconds: int,
) -> tuple[LoginTransaction, str] | None:
    """Atomically consumes the pending transaction and stores a one-time authorization code."""
    code = f"mvc_{secrets.token_urlsafe(32)}"
    with file.write() as rows:
        _ensure_tables(rows)
        found = rows.execute(
            """
            SELECT tx_id, client_id, redirect_uri, redirect_uri_provided_explicitly,
                   code_challenge, state, scopes_json, resource, csrf_token, expires_at
            FROM oauth_transactions
            WHERE tx_id = ? AND expires_at > ?
            """,
            (tx_id, now),
        ).fetchone()
        if found is None:
            return None
        _ = rows.execute("DELETE FROM oauth_transactions WHERE tx_id = ?", (tx_id,))
        _ = rows.execute("DELETE FROM oauth_codes WHERE expires_at <= ?", (now,))
        (
            tid,
            client_id,
            redirect_uri,
            explicit,
            code_challenge,
            state,
            scopes_json,
            resource,
            csrf_token,
            expires_at,
        ) = _TX_ROW.validate_python(found)
        _ = rows.execute(
            """
            INSERT INTO oauth_codes (
                code_sha256, client_id, caller, auth_tag, redirect_uri,
                redirect_uri_provided_explicitly, code_challenge, scopes_json, resource, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                hashlib.sha256(code.encode()).hexdigest(),
                client_id,
                caller,
                auth_tag,
                redirect_uri,
                explicit,
                code_challenge,
                scopes_json,
                resource,
                now + ttl_seconds,
            ),
        )
    tx = LoginTransaction(
        tx_id=tid,
        client_id=client_id,
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=bool(explicit),
        code_challenge=code_challenge,
        state=state,
        scopes=_SCOPES.validate_json(scopes_json),
        resource=resource,
        csrf_token=csrf_token,
        expires_at=expires_at,
    )
    return tx, code


def load_code(file: ServerFile, *, client_id: str, code: str, now: int) -> StoredCode | None:
    with file.read() as rows:
        if rows is None or not _has_table(rows, "oauth_codes"):
            return None
        found = rows.execute(
            """
            SELECT client_id, caller, auth_tag, redirect_uri, redirect_uri_provided_explicitly,
                   code_challenge, scopes_json, resource, expires_at
            FROM oauth_codes
            WHERE code_sha256 = ? AND client_id = ? AND expires_at > ?
            """,
            (hashlib.sha256(code.encode()).hexdigest(), client_id, now),
        ).fetchone()
    if found is None:
        return None
    (
        cid,
        caller,
        auth_tag,
        redirect_uri,
        explicit,
        code_challenge,
        scopes_json,
        resource,
        expires_at,
    ) = _CODE_ROW.validate_python(found)
    return StoredCode(
        client_id=cid,
        caller=caller,
        auth_tag=auth_tag,
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=bool(explicit),
        code_challenge=code_challenge,
        scopes=_SCOPES.validate_json(scopes_json),
        resource=resource,
        expires_at=expires_at,
    )


def exchange_code(
    file: ServerFile,
    *,
    client_id: str,
    code: str,
    now: int,
    access_ttl_seconds: int,
    refresh_ttl_seconds: int,
    current_password_tag: str | None,
) -> tuple[str, str, list[str]] | None:
    """Atomically consumes a single-use code and mints a paired access + refresh token."""
    access_token = f"mvo_{secrets.token_urlsafe(32)}"
    refresh_token = f"mvr_{secrets.token_urlsafe(32)}"
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    with file.write() as rows:
        _ensure_tables(rows)
        found = rows.execute(
            """
            SELECT client_id, caller, auth_tag, redirect_uri, redirect_uri_provided_explicitly,
                   code_challenge, scopes_json, resource, expires_at
            FROM oauth_codes
            WHERE code_sha256 = ? AND client_id = ? AND expires_at > ?
            """,
            (code_hash, client_id, now),
        ).fetchone()
        if found is None:
            return None
        _ = rows.execute("DELETE FROM oauth_codes WHERE code_sha256 = ?", (code_hash,))
        cid, caller, auth_tag, _, _, _, scopes_json, resource, _ = _CODE_ROW.validate_python(found)
        if not caller_is_active(
            rows, caller=caller, auth_tag=auth_tag, current_password_tag=current_password_tag
        ):
            return None
        _store_token_pair(
            rows,
            access_token=access_token,
            refresh_token=refresh_token,
            client_id=cid,
            caller=caller,
            auth_tag=auth_tag,
            scopes_json=scopes_json,
            resource=resource,
            access_expires_at=now + access_ttl_seconds,
            refresh_expires_at=now + refresh_ttl_seconds,
        )
    return access_token, refresh_token, _SCOPES.validate_json(scopes_json)


def load_access_token(
    file: ServerFile,
    *,
    token: str,
    now: int,
    current_password_tag: str | None,
) -> StoredAccessToken | None:
    with file.read() as rows:
        if rows is None or not _has_table(rows, "oauth_access_tokens"):
            return None
        found = rows.execute(
            """
            SELECT client_id, caller, auth_tag, scopes_json, resource, expires_at,
                   refresh_sha256, revoked
            FROM oauth_access_tokens
            WHERE token_sha256 = ? AND revoked = 0 AND expires_at > ?
            """,
            (hashlib.sha256(token.encode()).hexdigest(), now),
        ).fetchone()
        if found is None:
            return None
        cid, caller, auth_tag, scopes_json, resource, expires_at, refresh_sha, revoked = (
            _ACCESS_ROW.validate_python(found)
        )
        if not caller_is_active(
            rows, caller=caller, auth_tag=auth_tag, current_password_tag=current_password_tag
        ):
            return None
    return StoredAccessToken(
        client_id=cid,
        caller=caller,
        auth_tag=auth_tag,
        scopes=_SCOPES.validate_json(scopes_json),
        resource=resource,
        expires_at=expires_at,
        refresh_sha256=refresh_sha,
        revoked=bool(revoked),
    )


def load_refresh_token(
    file: ServerFile,
    *,
    client_id: str,
    token: str,
    now: int,
    current_password_tag: str | None,
) -> StoredRefreshToken | None:
    with file.read() as rows:
        if rows is None or not _has_table(rows, "oauth_refresh_tokens"):
            return None
        found = rows.execute(
            """
            SELECT client_id, caller, auth_tag, scopes_json, resource, expires_at, revoked
            FROM oauth_refresh_tokens
            WHERE token_sha256 = ? AND client_id = ? AND revoked = 0 AND expires_at > ?
            """,
            (hashlib.sha256(token.encode()).hexdigest(), client_id, now),
        ).fetchone()
        if found is None:
            return None
        cid, caller, auth_tag, scopes_json, resource, expires_at, revoked = (
            _REFRESH_ROW.validate_python(found)
        )
        if not caller_is_active(
            rows, caller=caller, auth_tag=auth_tag, current_password_tag=current_password_tag
        ):
            return None
    return StoredRefreshToken(
        client_id=cid,
        caller=caller,
        auth_tag=auth_tag,
        scopes=_SCOPES.validate_json(scopes_json),
        resource=resource,
        expires_at=expires_at,
        revoked=bool(revoked),
    )


def rotate_refresh_token(
    file: ServerFile,
    *,
    client_id: str,
    refresh_token: str,
    scopes: list[str],
    now: int,
    access_ttl_seconds: int,
    refresh_ttl_seconds: int,
    current_password_tag: str | None,
) -> tuple[str, str, list[str]] | None:
    """Atomically revokes the old refresh token and its paired access token, minting a new pair."""
    new_access = f"mvo_{secrets.token_urlsafe(32)}"
    new_refresh = f"mvr_{secrets.token_urlsafe(32)}"
    old_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
    with file.write() as rows:
        _ensure_tables(rows)
        found = rows.execute(
            """
            SELECT client_id, caller, auth_tag, scopes_json, resource, expires_at, revoked
            FROM oauth_refresh_tokens
            WHERE token_sha256 = ? AND client_id = ? AND revoked = 0 AND expires_at > ?
            """,
            (old_hash, client_id, now),
        ).fetchone()
        if found is None:
            return None
        cid, caller, auth_tag, scopes_json, resource, _, _ = _REFRESH_ROW.validate_python(found)
        _ = rows.execute(
            "UPDATE oauth_refresh_tokens SET revoked = 1 WHERE token_sha256 = ?", (old_hash,)
        )
        _ = rows.execute(
            "UPDATE oauth_access_tokens SET revoked = 1 WHERE refresh_sha256 = ?", (old_hash,)
        )
        if not caller_is_active(
            rows, caller=caller, auth_tag=auth_tag, current_password_tag=current_password_tag
        ):
            return None
        original_scopes = _SCOPES.validate_json(scopes_json)
        effective_scopes = scopes if scopes else original_scopes
        _store_token_pair(
            rows,
            access_token=new_access,
            refresh_token=new_refresh,
            client_id=cid,
            caller=caller,
            auth_tag=auth_tag,
            scopes_json=json.dumps(effective_scopes),
            resource=resource,
            access_expires_at=now + access_ttl_seconds,
            refresh_expires_at=now + refresh_ttl_seconds,
        )
    return new_access, new_refresh, effective_scopes


def revoke_token_value(file: ServerFile, token: str) -> None:
    """Revokes an access or refresh token, along with its paired token."""
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with file.write() as rows:
        _ensure_tables(rows)
        paired = rows.execute(
            "SELECT refresh_sha256 FROM oauth_access_tokens WHERE token_sha256 = ?",
            (token_hash,),
        ).fetchone()
        _ = rows.execute(
            "UPDATE oauth_access_tokens SET revoked = 1 WHERE token_sha256 = ?", (token_hash,)
        )
        if paired is not None and paired[0] is not None:
            _ = rows.execute(
                "UPDATE oauth_refresh_tokens SET revoked = 1 WHERE token_sha256 = ?",
                (str(paired[0]),),
            )
        _ = rows.execute(
            "UPDATE oauth_refresh_tokens SET revoked = 1 WHERE token_sha256 = ?", (token_hash,)
        )
        _ = rows.execute(
            "UPDATE oauth_access_tokens SET revoked = 1 WHERE refresh_sha256 = ?", (token_hash,)
        )


def _store_token_pair(
    rows: sqlite3.Connection,
    *,
    access_token: str,
    refresh_token: str,
    client_id: str,
    caller: str,
    auth_tag: str,
    scopes_json: str,
    resource: str | None,
    access_expires_at: int,
    refresh_expires_at: int,
) -> None:
    refresh_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
    _ = rows.execute(
        """
        INSERT INTO oauth_refresh_tokens (
            token_sha256, client_id, caller, auth_tag, scopes_json, resource, expires_at, revoked
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (refresh_hash, client_id, caller, auth_tag, scopes_json, resource, refresh_expires_at),
    )
    _ = rows.execute(
        """
        INSERT INTO oauth_access_tokens (
            token_sha256, client_id, caller, auth_tag, scopes_json, resource,
            expires_at, refresh_sha256, revoked
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (
            hashlib.sha256(access_token.encode()).hexdigest(),
            client_id,
            caller,
            auth_tag,
            scopes_json,
            resource,
            access_expires_at,
            refresh_hash,
        ),
    )
