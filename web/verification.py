"""Python port of Verify-web's OAuth2 verification service.

The original JavaScript implementation is licensed under Apache-2.0.
This Python implementation preserves its protocol and database schema.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

log = logging.getLogger("verification.web")
DISCORD_API = "https://discord.com/api/v10"
SCOPES = "identify email guilds.join"
LEASE_MS = 2 * 60 * 1000
MAX_ATTEMPTS = 5


class Settings:
    def __init__(self) -> None:
        self.base_url = os.getenv("VERIFY_BASE_URL", os.getenv("BASE_URL", "")).rstrip("/")
        self.redirect_uri = os.getenv("VERIFY_REDIRECT_URI", os.getenv("REDIRECT_URI", ""))
        self.client_id = os.getenv("DISCORD_CLIENT_ID", "")
        self.client_secret = os.getenv("DISCORD_CLIENT_SECRET", "")
        self.bot_api_secret = os.getenv("VERIFY_BOT_API_SECRET", os.getenv("BOT_API_SECRET", ""))
        self.encryption_key = os.getenv("VERIFY_JOB_ENCRYPTION_KEY", os.getenv("JOB_ENCRYPTION_KEY", ""))
        self.webhook_url = os.getenv("VERIFY_WEBHOOK_URL", os.getenv("WEBHOOK_URL", ""))
        self.database_path = Path(os.getenv("VERIFY_DATABASE_PATH", os.getenv("DATABASE_PATH", "./data/verification.sqlite"))).resolve()
        self.trust_proxy_hops = max(0, int(os.getenv("TRUST_PROXY_HOPS", "0")))

    def validate(self) -> None:
        if not self.base_url.startswith("https://") or not self.redirect_uri.startswith("https://"):
            raise RuntimeError("VERIFY_BASE_URL と VERIFY_REDIRECT_URI は https:// で指定してください。")
        if not self.client_id or not self.client_secret:
            raise RuntimeError("DISCORD_CLIENT_ID と DISCORD_CLIENT_SECRET が必要です。")
        if len(self.bot_api_secret) < 32:
            raise RuntimeError("VERIFY_BOT_API_SECRET は32文字以上にしてください。")
        if len(self.encryption_key) != 64:
            raise RuntimeError("VERIFY_JOB_ENCRYPTION_KEY は32バイトを表す64桁の16進数にしてください。")
        try:
            bytes.fromhex(self.encryption_key)
        except ValueError as exc:
            raise RuntimeError("VERIFY_JOB_ENCRYPTION_KEY は16進数で指定してください。") from exc
        expected_redirect = self.base_url + "/auth/callback"
        if self.redirect_uri.rstrip("/") != expected_redirect:
            raise RuntimeError("VERIFY_REDIRECT_URI は VERIFY_BASE_URL + /auth/callback と一致させてください。")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def database(settings: Settings):
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.database_path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def initialize_database(settings: Settings) -> None:
    with database(settings) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS verification_jobs (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, username TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '', encrypted_token TEXT NOT NULL,
            iv TEXT NOT NULL, auth_tag TEXT NOT NULL, ip_address TEXT NOT NULL,
            created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0, lease_until INTEGER,
            completed_at TEXT, last_error TEXT
        )""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(verification_jobs)")}
        if "email" not in columns:
            db.execute("ALTER TABLE verification_jobs ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        db.execute("CREATE INDEX IF NOT EXISTS idx_verification_jobs_status ON verification_jobs(status, created_at)")
        db.execute("CREATE TABLE IF NOT EXISTS oauth_states (state_hash TEXT PRIMARY KEY, expires_at INTEGER NOT NULL)")


def encrypt_token(settings: Settings, token: str) -> tuple[str, str, str]:
    nonce = secrets.token_bytes(12)
    combined = AESGCM(bytes.fromhex(settings.encryption_key)).encrypt(nonce, token.encode(), None)
    ciphertext, tag = combined[:-16], combined[-16:]
    return (
        base64.b64encode(ciphertext).decode(),
        base64.b64encode(nonce).decode(),
        base64.b64encode(tag).decode(),
    )


def decrypt_token(settings: Settings, row: sqlite3.Row) -> str:
    ciphertext = base64.b64decode(row["encrypted_token"])
    nonce = base64.b64decode(row["iv"])
    tag = base64.b64decode(row["auth_tag"])
    return AESGCM(bytes.fromhex(settings.encryption_key)).decrypt(nonce, ciphertext + tag, None).decode()


def client_ip(request: Request, settings: Settings) -> str:
    peer = request.client.host if request.client else "unknown"
    if settings.trust_proxy_hops <= 0:
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    chain = [part.strip() for part in forwarded.split(",") if part.strip()]
    if not chain:
        return peer
    # Trust only the configured number of proxies from the right side.
    candidates = chain + [peer]
    index = max(0, len(candidates) - settings.trust_proxy_hops - 1)
    return candidates[index][:100]


def make_page(title: str, message: str) -> HTMLResponse:
    safe_title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    safe_message = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return HTMLResponse(f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{safe_title}</title>
<link rel="stylesheet" href="/style.css"></head><body><main class="card">
<div class="mark">!</div><h1>{safe_title}</h1><p class="description">{safe_message}</p>
<a class="button secondary" href="/">トップページへ戻る</a></main></body></html>""")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    settings.validate()
    initialize_database(settings)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    static_dir = Path(__file__).resolve().parent / "public"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    windows: dict[str, deque[float]] = defaultdict(deque)

    @app.middleware("http")
    async def security_and_rate_limit(request: Request, call_next):
        path = request.url.path
        if path.startswith("/auth/"):
            limit, period = 20, 15 * 60
        elif path.startswith("/internal/"):
            limit, period = 120, 60
        else:
            limit, period = 0, 0
        if limit:
            ip = client_ip(request, settings)
            now = time.monotonic()
            queue = windows[ip]
            while queue and queue[0] <= now - period:
                queue.popleft()
            if len(queue) >= limit:
                return JSONResponse({"success": False, "error": "rate_limited"}, status_code=429)
            queue.append(now)
            if len(windows) > 4096:
                for key in list(windows)[:1024]:
                    if not windows[key] or windows[key][-1] <= now - 3600:
                        windows.pop(key, None)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; img-src 'self' data:; base-uri 'self'; frame-ancestors 'none'"
        response.headers["Cache-Control"] = "no-store" if path.startswith(("/auth/", "/internal/")) else "public, max-age=300"
        return response

    def require_bot_auth(request: Request) -> None:
        supplied = request.headers.get("authorization", "")
        if not supplied.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="unauthorized")
        token = supplied[7:]
        if not hmac.compare_digest(token.encode(), settings.bot_api_secret.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    async def discord_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        async with httpx.AsyncClient(timeout=12) as client:
            return await client.request(method, url, **kwargs)

    async def send_webhook(payload: dict[str, Any]) -> None:
        if not settings.webhook_url or "WEBHOOK_ID" in settings.webhook_url:
            return
        try:
            response = await discord_request("POST", settings.webhook_url, json=payload)
            response.raise_for_status()
        except httpx.HTTPError:
            log.exception("Verification webhook notification failed")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return (static_dir / "index.html").read_text(encoding="utf-8")

    @app.get("/style.css")
    async def stylesheet():
        return Response((static_dir / "style.css").read_text(encoding="utf-8"), media_type="text/css")

    @app.get("/success.html", response_class=HTMLResponse)
    async def success():
        return (static_dir / "success.html").read_text(encoding="utf-8")

    @app.get("/auth/discord")
    async def auth_start():
        state = secrets.token_hex(32)
        state_hash = hashlib.sha256(state.encode()).hexdigest()
        now_ms = int(time.time() * 1000)
        with database(settings) as db:
            db.execute("DELETE FROM oauth_states WHERE expires_at < ?", (now_ms,))
            db.execute("INSERT INTO oauth_states (state_hash, expires_at) VALUES (?, ?)", (state_hash, now_ms + 10 * 60 * 1000))
        params = urlencode({
            "client_id": settings.client_id,
            "response_type": "code",
            "redirect_uri": settings.redirect_uri,
            "scope": SCOPES,
            "state": state,
            "prompt": "consent",
        })
        return RedirectResponse("https://discord.com/oauth2/authorize?" + params, status_code=302)

    @app.get("/auth/callback")
    async def auth_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None):
        if error:
            return make_page("認証がキャンセルされました", "Discord認証がキャンセルされました。")
        if not code or not state or len(state) > 256:
            return make_page("認証エラー", "認証状態を確認できませんでした。最初からやり直してください。")
        state_hash = hashlib.sha256(state.encode()).hexdigest()
        now_ms = int(time.time() * 1000)
        with database(settings) as db:
            row = db.execute("SELECT expires_at FROM oauth_states WHERE state_hash=?", (state_hash,)).fetchone()
            if not row or row["expires_at"] < now_ms:
                db.execute("DELETE FROM oauth_states WHERE state_hash=?", (state_hash,))
                return make_page("認証エラー", "認証状態が無効または期限切れです。最初からやり直してください。")
            # Consume state before exchanging the authorization code: it is one-time use.
            db.execute("DELETE FROM oauth_states WHERE state_hash=?", (state_hash,))
        try:
            token_response = await discord_request(
                "POST", DISCORD_API + "/oauth2/token",
                data={
                    "client_id": settings.client_id,
                    "client_secret": settings.client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": settings.redirect_uri,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            token_data = token_response.json()
            if not token_response.is_success or not token_data.get("access_token"):
                log.warning("Discord OAuth token exchange failed with status %s", token_response.status_code)
                return make_page("認証エラー", "Discordトークンを取得できませんでした。最初からやり直してください。")
            access_token = token_data["access_token"]
            user_response = await discord_request("GET", DISCORD_API + "/users/@me", headers={"Authorization": "Bearer " + access_token})
            user = user_response.json()
            if not user_response.is_success or not user.get("id"):
                return make_page("認証エラー", "Discordユーザー情報を取得できませんでした。")
            encrypted, iv, auth_tag = encrypt_token(settings, access_token)
            job_id = str(uuid.uuid4())
            with database(settings) as db:
                db.execute("""INSERT INTO verification_jobs
                    (id,user_id,username,email,encrypted_token,iv,auth_tag,ip_address,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?)""", (
                    job_id, str(user["id"]), str(user.get("username", "unknown"))[:100],
                    str(user.get("email") or "")[:254], encrypted, iv, auth_tag,
                    client_ip(request, settings), utc_now(),
                ))
            return RedirectResponse("/success.html", status_code=303)
        except (httpx.HTTPError, ValueError, KeyError):
            log.exception("OAuth callback processing failed")
            return make_page("認証エラー", "認証処理中にエラーが発生しました。時間をおいて再度お試しください。")

    @app.get("/internal/jobs/next")
    async def next_job(request: Request):
        require_bot_auth(request)
        now_ms = int(time.time() * 1000)
        with database(settings) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE verification_jobs SET status='failed', encrypted_token='', iv='', auth_tag='',
                lease_until=NULL, last_error='worker_lease_expired'
                WHERE status='processing' AND attempts >= ? AND lease_until < ?""", (MAX_ATTEMPTS, now_ms))
            row = db.execute("""SELECT * FROM verification_jobs WHERE attempts < ?
                AND (status='pending' OR (status='processing' AND lease_until < ?))
                ORDER BY created_at ASC LIMIT 1""", (MAX_ATTEMPTS, now_ms)).fetchone()
            if not row:
                db.commit()
                return Response(status_code=204)
            db.execute("""UPDATE verification_jobs SET status='processing', attempts=attempts+1, lease_until=?
                WHERE id=?""", (now_ms + LEASE_MS, row["id"]))
            db.commit()
        try:
            access_token = decrypt_token(settings, row)
        except Exception:
            log.exception("Could not decrypt verification job token")
            with database(settings) as db:
                db.execute("""UPDATE verification_jobs SET status='failed', encrypted_token='', iv='', auth_tag='',
                    last_error='token_decryption_failed', lease_until=NULL WHERE id=?""", (row["id"],))
            raise HTTPException(status_code=500, detail="job_decryption_failed")
        return {
            "jobId": row["id"],
            "userId": row["user_id"],
            "accessToken": access_token,
            "attempt": row["attempts"] + 1,
        }

    @app.post("/internal/jobs/{job_id}/complete")
    async def complete_job(job_id: str, request: Request):
        require_bot_auth(request)
        with database(settings) as db:
            job = db.execute("SELECT * FROM verification_jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise HTTPException(status_code=404, detail="job_not_found")
            if job["status"] == "completed":
                return {"success": True, "alreadyCompleted": True}
            db.execute("""UPDATE verification_jobs SET status='completed', completed_at=?, encrypted_token='',
                iv='', auth_tag='', lease_until=NULL, last_error=NULL WHERE id=?""", (utc_now(), job_id))
        await send_webhook({"embeds": [{
            "title": "Discord認証成功", "color": 0x57F287,
            "fields": [
                {"name": "Discord User ID", "value": job["user_id"], "inline": False},
                {"name": "Username", "value": job["username"], "inline": True},
                {"name": "メールアドレス", "value": job["email"] or "Discordから取得できませんでした", "inline": False},
                {"name": "認証日時 (UTC)", "value": job["created_at"], "inline": False},
                {"name": "IPアドレス", "value": job["ip_address"], "inline": False},
                {"name": "サーバー参加・ロール付与", "value": "成功", "inline": True},
            ],
            "footer": {"text": "Verification System"},
        }]})
        return {"success": True}

    @app.post("/internal/jobs/{job_id}/fail")
    async def fail_job(job_id: str, request: Request):
        require_bot_auth(request)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        with database(settings) as db:
            job = db.execute("SELECT * FROM verification_jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise HTTPException(status_code=404, detail="job_not_found")
            if job["status"] == "completed":
                return {"success": True, "alreadyCompleted": True}
            reason = str(body.get("error", "verification_failed"))[:120]
            retrying = job["attempts"] < MAX_ATTEMPTS
            if retrying:
                db.execute("UPDATE verification_jobs SET status='pending', lease_until=NULL, last_error=? WHERE id=?", (reason, job_id))
            else:
                db.execute("""UPDATE verification_jobs SET status='failed', encrypted_token='', iv='', auth_tag='',
                    lease_until=NULL, last_error=? WHERE id=?""", (reason, job_id))
        return {"success": True, "retrying": retrying}

    @app.get("/health")
    async def health():
        return {"ok": True}

    return app
