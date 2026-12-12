from __future__ import annotations

import asyncio
import contextlib
import hmac
import html
import json
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from fastmcp.server.auth import OAuthProvider
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.routing import Route

ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 365 * 24 * 3600
AUTH_CODE_TTL_SECONDS = 300
PENDING_CONSENT_TTL_SECONDS = 600

ALLOWED_REDIRECT_PATTERNS = [
    re.compile(r"^https://oauth-redirect[a-z0-9-]*\.googleusercontent\.com/(r|a)/.*$"),
    re.compile(r"^https://gemini\.google\.com/.*$"),
    re.compile(r"^http://127\.0\.0\.1(:\d+)?/.*$"),
    re.compile(r"^http://localhost(:\d+)?/.*$"),
]


def is_redirect_uri_allowed(uri: str) -> bool:
    return any(p.match(uri) for p in ALLOWED_REDIRECT_PATTERNS)


class PersistentNonRotatingOAuthProvider(OAuthProvider):
    """OAuth 2.1 + PKCE (S256) + DCR provider with SQLite persistence and
    strictly Non-rotating Refresh Tokens (required by Gemini Custom Apps)."""

    def __init__(
        self,
        *,
        base_url: str,
        db_path: Path,
        admin_passcode: str,
        required_scopes: list[str] | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            issuer_url=base_url,
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=["mcp:tools"],
                default_scopes=["mcp:tools"],
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=required_scopes or ["mcp:tools"],
        )
        self.db_path = db_path
        self.admin_passcode = admin_passcode
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._failed_consent_attempts: dict[str, list[float]] = {}
        self._token_cache: dict[str, tuple[AccessToken, float]] = {}
        self._init_db()

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_pending (
                    req_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_access_tokens (
                    token TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    resource TEXT
                );
                CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
                    token TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                """
            )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        def _query() -> str | None:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT payload_json FROM oauth_clients WHERE client_id = ?", (client_id,)
                ).fetchone()
            return str(row["payload_json"]) if row else None

        payload_json = await asyncio.to_thread(_query)
        if not payload_json:
            return None
        return OAuthClientInformationFull.model_validate_json(payload_json)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise ValueError("client_id is required")
        if client_info.redirect_uris:
            for uri in client_info.redirect_uris:
                if not is_redirect_uri_allowed(str(uri)):
                    raise ValueError(f"Redirect URI not permitted by LZX gateway policy: {uri}")
        payload = client_info.model_dump_json()

        def _write() -> None:
            with self._conn() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO oauth_clients (client_id, payload_json, created_at) VALUES (?, ?, ?)",
                    (client_info.client_id, payload, int(time.time())),
                )

        await asyncio.to_thread(_write)

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        redirect_uri = str(params.redirect_uri)
        if not is_redirect_uri_allowed(redirect_uri):
            raise ValueError(f"Redirect URI not allowed: {redirect_uri}")

        req_id = secrets.token_urlsafe(24)
        payload = {
            "state": params.state,
            "scopes": list(params.scopes or ["mcp:tools"]),
            "code_challenge": params.code_challenge,
            "redirect_uri": redirect_uri,
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": params.resource,
        }

        def _insert_pending() -> None:
            with self._conn() as conn:
                conn.execute("DELETE FROM oauth_pending WHERE expires_at < ?", (time.time(),))
                conn.execute(
                    "INSERT INTO oauth_pending (req_id, client_id, params_json, expires_at) VALUES (?, ?, ?, ?)",
                    (req_id, client.client_id, json.dumps(payload), time.time() + PENDING_CONSENT_TTL_SECONDS),
                )

        await asyncio.to_thread(_insert_pending)
        return f"{str(self.base_url).rstrip('/')}/oauth/consent?{urlencode({'req': req_id})}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        def _query() -> tuple[str, str, float] | None:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT client_id, payload_json, expires_at FROM oauth_codes WHERE code = ?",
                    (authorization_code,),
                ).fetchone()
                if not row:
                    return None
                if float(row["expires_at"]) < time.time():
                    conn.execute("DELETE FROM oauth_codes WHERE code = ?", (authorization_code,))
                    return None
                return str(row["client_id"]), str(row["payload_json"]), float(row["expires_at"])

        rec = await asyncio.to_thread(_query)
        if not rec or rec[0] != client.client_id:
            return None
        data = json.loads(rec[1])
        return AuthorizationCode(
            code=authorization_code,
            scopes=data["scopes"],
            expires_at=rec[2],
            client_id=client.client_id,
            code_challenge=data["code_challenge"],
            redirect_uri=data["redirect_uri"],
            redirect_uri_provided_explicitly=data["redirect_uri_provided_explicitly"],
            resource=data.get("resource"),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        scopes = authorization_code.scopes or ["mcp:tools"]
        now = int(time.time())
        access_value = f"lzx_at_{secrets.token_urlsafe(32)}"
        refresh_value = f"lzx_rt_{secrets.token_urlsafe(40)}"

        def _exchange() -> int:
            with self._conn() as conn:
                deleted = conn.execute(
                    "DELETE FROM oauth_codes WHERE code = ? AND client_id = ?",
                    (authorization_code.code, client.client_id),
                ).rowcount
                if deleted == 0:
                    return 0
                conn.execute("DELETE FROM oauth_access_tokens WHERE expires_at < ?", (now,))
                conn.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (time.time(),))
                conn.execute(
                    "INSERT INTO oauth_access_tokens (token, client_id, scopes_json, expires_at, resource) VALUES (?, ?, ?, ?, ?)",
                    (access_value, client.client_id, json.dumps(scopes), now + ACCESS_TOKEN_TTL_SECONDS, authorization_code.resource),
                )
                conn.execute(
                    "INSERT INTO oauth_refresh_tokens (token, client_id, scopes_json, expires_at) VALUES (?, ?, ?, ?)",
                    (refresh_value, client.client_id, json.dumps(scopes), now + REFRESH_TOKEN_TTL_SECONDS),
                )
                return deleted

        deleted = await asyncio.to_thread(_exchange)
        if deleted == 0:
            raise TokenError("invalid_grant", "Authorization code not found or already used.")

        return OAuthToken(
            access_token=access_value,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            refresh_token=refresh_value,
            scope=" ".join(scopes),
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        def _query() -> tuple[str, str, int] | None:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT client_id, scopes_json, expires_at FROM oauth_refresh_tokens WHERE token = ?",
                    (refresh_token,),
                ).fetchone()
            if not row:
                return None
            return str(row["client_id"]), str(row["scopes_json"]), int(row["expires_at"])

        rec = await asyncio.to_thread(_query)
        if not rec or rec[0] != client.client_id:
            return None
        if rec[2] < int(time.time()):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=rec[0],
            scopes=json.loads(rec[1]),
            expires_at=rec[2],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        # STRICTLY NON-ROTATING: keep the same refresh_token valid forever (until expiry/revoke).
        effective_scopes = scopes or refresh_token.scopes or ["mcp:tools"]
        now = int(time.time())
        new_access = f"lzx_at_{secrets.token_urlsafe(32)}"
        expires_at = now + ACCESS_TOKEN_TTL_SECONDS

        def _insert() -> None:
            with self._conn() as conn:
                conn.execute("DELETE FROM oauth_access_tokens WHERE expires_at <= ?", (now,))
                conn.execute(
                    "INSERT INTO oauth_access_tokens (token, client_id, scopes_json, expires_at, resource) VALUES (?, ?, ?, ?, ?)",
                    (new_access, client.client_id, json.dumps(effective_scopes), expires_at, getattr(refresh_token, "resource", None)),
                )

        await asyncio.to_thread(_insert)
        return OAuthToken(
            access_token=new_access,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            refresh_token=refresh_token.token,
            scope=" ".join(effective_scopes),
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        now_f = time.time()
        cached = self._token_cache.get(token)
        if cached is not None:
            tok_obj, cache_exp = cached
            if now_f < cache_exp and (tok_obj.expires_at is None or int(now_f) <= tok_obj.expires_at):
                return tok_obj
            self._token_cache.pop(token, None)

        def _query() -> AccessToken | None:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT client_id, scopes_json, expires_at, resource FROM oauth_access_tokens WHERE token = ?",
                    (token,),
                ).fetchone()
                if not row:
                    return None
                if int(row["expires_at"]) < int(time.time()):
                    conn.execute("DELETE FROM oauth_access_tokens WHERE token = ?", (token,))
                    return None
                return AccessToken(
                    token=token,
                    client_id=row["client_id"],
                    scopes=json.loads(row["scopes_json"]),
                    expires_at=int(row["expires_at"]),
                    resource=row["resource"],
                )

        tok = await asyncio.to_thread(_query)
        if tok is not None:
            if len(self._token_cache) >= 256:
                self._token_cache.clear()
            self._token_cache[token] = (tok, now_f + 60.0)
        return tok

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._token_cache.pop(token.token, None)

        def _delete() -> None:
            with self._conn() as conn:
                conn.execute("DELETE FROM oauth_access_tokens WHERE token = ?", (token.token,))
                conn.execute("DELETE FROM oauth_refresh_tokens WHERE token = ?", (token.token,))

        await asyncio.to_thread(_delete)

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path=mcp_path)
        routes.append(Route("/oauth/consent", endpoint=self._handle_consent, methods=["GET", "POST"]))
        return routes

    def _client_ip(self, request: Request) -> str:
        peer = request.client.host if request.client else "unknown"
        if peer in ("127.0.0.1", "::1", "localhost"):
            xff = request.headers.get("x-forwarded-for", "")
            if xff:
                # Reverse proxy (Caddy over local SSH tunnel) appends true client IP to the right;
                # never trust the spoofable leftmost client-supplied entry.
                hops = [h.strip() for h in xff.split(",") if h.strip()]
                for hop in reversed(hops):
                    if hop not in ("127.0.0.1", "::1", "localhost"):
                        return hop
                if hops:
                    return hops[-1]
        return peer

    def _is_rate_limited(self, ip: str, now: float) -> bool:
        window = 600.0
        raw = self._failed_consent_attempts.get(ip)
        if not raw:
            return False
        attempts = [t for t in raw if now - t < window]
        if attempts:
            self._failed_consent_attempts[ip] = attempts
        else:
            self._failed_consent_attempts.pop(ip, None)
        return len(attempts) >= 5

    def _record_failed_attempt(self, ip: str, now: float) -> int:
        window = 600.0
        attempts = [t for t in self._failed_consent_attempts.get(ip, []) if now - t < window]
        attempts.append(now)
        self._failed_consent_attempts[ip] = attempts
        return len(attempts)

    async def _handle_consent(self, request: Request) -> HTMLResponse | RedirectResponse:
        if request.method == "GET":
            req_id = request.query_params.get("req", "")
            pending = await asyncio.to_thread(self._load_pending, req_id)
            if not pending:
                return HTMLResponse("<h3>Authorization request expired or invalid.</h3>", status_code=400)
            return HTMLResponse(self._render_consent_html(req_id, pending, error=""))

        ip = self._client_ip(request)
        now = time.time()
        if self._is_rate_limited(ip, now):
            return HTMLResponse(
                "<h3>Too many failed passcode attempts. Please retry after 10 minutes.</h3>",
                status_code=429,
            )

        form = await request.form()
        req_id = str(form.get("req", ""))
        passcode = str(form.get("passcode", "")).strip()
        action = str(form.get("action", "approve"))
        pending = await asyncio.to_thread(self._load_pending, req_id)
        if not pending:
            return HTMLResponse("<h3>Authorization request expired or invalid.</h3>", status_code=400)

        params = json.loads(pending["params_json"])
        if action == "deny":
            def _del_pending() -> None:
                with self._conn() as conn:
                    conn.execute("DELETE FROM oauth_pending WHERE req_id = ?", (req_id,))

            await asyncio.to_thread(_del_pending)
            err_uri = construct_redirect_uri(
                params["redirect_uri"], error="access_denied", state=params.get("state")
            )
            return RedirectResponse(err_uri, status_code=302)

        if not hmac.compare_digest(passcode, self.admin_passcode):
            fails = self._record_failed_attempt(ip, now)
            remaining = max(0, 5 - fails)
            return HTMLResponse(
                self._render_consent_html(
                    req_id,
                    pending,
                    error=f"口令错误（剩余重试次数：{remaining}），请检查 .secrets/secrets.json 中的 admin_passcode。",
                ),
                status_code=429 if remaining == 0 else 403,
            )

        self._failed_consent_attempts.pop(ip, None)

        code = f"lzx_ac_{secrets.token_urlsafe(32)}"

        def _issue_code() -> bool:
            with self._conn() as conn:
                cur = conn.execute("DELETE FROM oauth_pending WHERE req_id = ?", (req_id,))
                if cur.rowcount != 1:
                    return False
                conn.execute(
                    "INSERT INTO oauth_codes (code, client_id, payload_json, expires_at) VALUES (?, ?, ?, ?)",
                    (code, pending["client_id"], pending["params_json"], time.time() + AUTH_CODE_TTL_SECONDS),
                )
                return True

        issued = await asyncio.to_thread(_issue_code)
        if not issued:
            return HTMLResponse("<h3>Authorization request already consumed or expired.</h3>", status_code=400)
        redirect_url = construct_redirect_uri(
            params["redirect_uri"], code=code, state=params.get("state")
        )
        return RedirectResponse(redirect_url, status_code=302)

    def _load_pending(self, req_id: str) -> sqlite3.Row | None:
        if not req_id:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT req_id, client_id, params_json, expires_at FROM oauth_pending WHERE req_id = ?",
                (req_id,),
            ).fetchone()
        if not row or float(row["expires_at"]) < time.time():
            return None
        return row

    def _render_consent_html(self, req_id: str, pending: sqlite3.Row, error: str) -> str:
        params = json.loads(pending["params_json"])
        redirect_host = urlparse(params["redirect_uri"]).netloc
        err_html = f'<p style="color:#d93025;font-weight:600">{html.escape(error)}</p>' if error else ""
        return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LZX Remote MCP 授权确认</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
.card{{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:28px;max-width:420px;width:92%;box-shadow:0 20px 45px rgba(0,0,0,.4)}}
h2{{margin:0 0 10px;font-size:20px}}
.meta{{font-size:13px;color:#94a3b8;background:#0f172a;padding:12px;border-radius:8px;margin:14px 0;word-break:break-all}}
input{{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#f8fafc;font-size:15px;margin:8px 0 16px}}
.row{{display:flex;gap:10px}}
button{{flex:1;padding:10px 14px;border:0;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer}}
.ok{{background:#2563eb;color:#fff}}
.no{{background:#334155;color:#e2e8f0}}
</style></head><body>
<div class="card">
<h2>LZX Remote MCP 授权确认</h2>
<div class="meta">
<div><b>Client ID:</b> {html.escape(pending["client_id"])}</div>
<div><b>回调域:</b> {html.escape(redirect_host)}</div>
<div><b>Scopes:</b> {html.escape(" ".join(params.get("scopes", [])))}</div>
</div>
{err_html}
<form method="post" action="/oauth/consent">
<input type="hidden" name="req" value="{html.escape(req_id)}">
<label for="passcode">输入 LZX 管理员口令 (admin_passcode)</label>
<input id="passcode" name="passcode" type="password" autocomplete="current-password" autofocus required>
<div class="row">
<button class="ok" type="submit" name="action" value="approve">批准授权</button>
<button class="no" type="submit" name="action" value="deny" formnovalidate>拒绝</button>
</div>
</form>
</div></body></html>"""
