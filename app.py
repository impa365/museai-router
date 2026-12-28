# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Muse Router — API local compatível com OpenAI para o muse.ai.

Modos:
  MUSE_ROUTER_MODE=mock        → respostas simuladas (teste da API)
  MUSE_ROUTER_MODE=playwright  → navegador headless (em implementação)

Rodar:
  python -m uvicorn app:app --host 127.0.0.1 --port 8787
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from api_keys import ALLOWED_MODELS, ApiKeyStore
from muse_client import (
    MAX_REF_BYTES,
    MAX_REF_TOTAL,
    MAX_REFS,
    MEDIA_DIR,
    MuseAuthError,
    MuseSessionUnavailable,
    get_client,
    normalize_reference,
    renew_session,
)
from pix import (
    PIX_CITY,
    PIX_DESCRIPTION,
    PIX_NAME,
    build_pix_payload,
    qr_png,
    qr_svg,
)
from threads import ThreadStore
from tooling import (
    EmulationError,
    ResponseFormatError,
    ToolSpecError,
    compose_prompt,
    execute_emulated,
    make_tool_spec,
    spec_is_active,
)
from remote_login import RemoteLoginManager
from vault import CookieVault

VERSION = "0.9.0"
MODE = os.environ.get("MUSE_ROUTER_MODE", "mock").strip().lower()
KEEPALIVE_INTERVAL = int(os.environ.get("MUSE_ROUTER_KEEPALIVE_SECONDS", "900"))
# Muse Video 2 (dez/2026): clipes de 4–30s com áudio sincronizado. Acima de 30s
# o próprio muse.ai divide em cenas/pergunta se pode continuar; o router recusa
# para a automação não ficar presa numa confirmação.
VIDEO_MIN_SECONDS = 4
MAX_VIDEO_SECONDS = int(os.environ.get("MUSE_ROUTER_MAX_VIDEO_SECONDS", "30"))
# Tarefas assíncronas esperam a conta ficar livre em vez de morrer com 409.
MEDIA_QUEUE_WAIT = float(os.environ.get("MUSE_ROUTER_MEDIA_QUEUE_SECONDS", "3600"))

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("MUSE_ROUTER_DATA_DIR") or (BASE_DIR / "data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)


def _harden_data_dir() -> None:
    """Restringe data/ ao usuário atual (ACL no Windows, 0700 no resto)."""
    if os.environ.get("MUSE_ROUTER_HARDEN_DATA", "1") == "0":
        return
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME") or os.environ.get("USER")
            if user:
                subprocess.run(
                    ["icacls", str(DATA_DIR), "/inheritance:r",
                     "/grant:r", f"{user}:(OI)(CI)F"],
                    capture_output=True, timeout=15, check=False,
                )
        else:
            os.chmod(DATA_DIR, 0o700)
    except Exception:  # noqa: BLE001
        pass


_harden_data_dir()
ADMIN_PASSWORD_FILE = DATA_DIR / "admin_password.txt"
ADMIN_SECRET_FILE = DATA_DIR / ".admin_secret"
API_KEY_FILE = DATA_DIR / "api_key.txt"
AUDIT_FILE = DATA_DIR / "audit.log"
SESSION_TTL = 12 * 3600
SESSION_COOKIE = "muse_admin"
CSRF_HEADER = "x-muse-csrf"


def _load_admin_password() -> str:
    env = os.environ.get("MUSE_ROUTER_ADMIN_PASSWORD", "").strip()
    if env:
        return env
    if ADMIN_PASSWORD_FILE.exists():
        value = ADMIN_PASSWORD_FILE.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = secrets.token_urlsafe(12)
    ADMIN_PASSWORD_FILE.write_text(value, encoding="utf-8")
    try:
        os.chmod(ADMIN_PASSWORD_FILE, 0o600)
    except OSError:
        pass
    return value


def _load_admin_secret() -> bytes:
    env = os.environ.get("MUSE_ROUTER_ADMIN_SECRET", "").strip()
    if env:
        return env.encode("utf-8")
    if ADMIN_SECRET_FILE.exists():
        value = ADMIN_SECRET_FILE.read_bytes().strip()
        if value:
            return value
    value = secrets.token_bytes(32)
    ADMIN_SECRET_FILE.write_bytes(value)
    try:
        os.chmod(ADMIN_SECRET_FILE, 0o600)
    except OSError:
        pass
    return value


def _load_api_key() -> str:
    env = os.environ.get("MUSE_ROUTER_API_KEY", "").strip()
    if env:
        return env
    if API_KEY_FILE.exists():
        return API_KEY_FILE.read_text(encoding="utf-8").strip()
    return ""


API_KEY = _load_api_key()
ADMIN_PASSWORD = _load_admin_password()
ADMIN_SECRET = _load_admin_secret()
KEY_STORE = ApiKeyStore(DATA_DIR / "api_keys.json")
THREAD_STORE = ThreadStore(DATA_DIR / "threads.json")

vault = CookieVault()
client = get_client(MODE)
if hasattr(client, "bind_vault"):
    client.bind_vault(vault)

_last_renew: dict[str, float] = {}
_last_renew_lock = threading.Lock()

_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
_LOGIN_LOCK = threading.Lock()


def _audit(action: str, detail: str = "") -> None:
    try:
        with open(AUDIT_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": int(time.time()),
                "action": action,
                "detail": str(detail)[:500],
            }, ensure_ascii=False) + "\n")
    except OSError:
        pass


LOGIN_MANAGER = RemoteLoginManager(vault, audit=_audit)


def _is_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").lower()
    return request.url.scheme == "https" or "https" in proto


def _session_token(expires: int) -> str:
    sig = hmac.new(
        ADMIN_SECRET, f"muse-admin:{expires}".encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    return f"{expires}.{sig}"


def _verify_session(value: str | None) -> bool:
    if not value or "." not in value:
        return False
    raw_exp, sig = value.split(".", 1)
    try:
        expires = int(raw_exp)
    except ValueError:
        return False
    if expires < time.time():
        return False
    expected = hmac.new(
        ADMIN_SECRET, f"muse-admin:{expires}".encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


def _login_rate_check(ip: str) -> None:
    now = time.time()
    with _LOGIN_LOCK:
        attempts = [t for t in _LOGIN_ATTEMPTS.get(ip, []) if now - t < 60]
        if len(attempts) >= 5:
            raise HTTPException(
                status_code=429,
                detail="muitas tentativas; aguarde 1 minuto",
                headers={"Retry-After": "60"},
            )
        attempts.append(now)
        _LOGIN_ATTEMPTS[ip] = attempts


class AccountsBusy(RuntimeError):
    """Há conta configurada, mas todas estão em uso além do tempo de espera."""

    def __init__(self, retry_after: int = 30) -> None:
        self.retry_after = retry_after
        super().__init__("muse_accounts_busy")


class AccountPool:
    """Empréstimo exclusivo por conta: evita duas requisições na mesma sessão."""

    def __init__(self) -> None:
        self.busy: set[str] = set()
        self.cond = threading.Condition()

    def acquire(self, account_id: str | None = None,
                exclude: set[str] | None = None,
                wait: float = 300.0,
                allowed: set[str] | None = None) -> dict[str, Any] | None:
        exclude = set(exclude or [])
        allowed_ids = set(allowed or [])
        deadline = time.time() + wait
        with self.cond:
            eligible = []
            for item in vault.list_accounts():
                acc = vault.get_account(item["id"])
                if not acc or not acc.get("enabled", True):
                    continue
                if allowed_ids and acc["id"] not in allowed_ids:
                    continue
                eligible.append(acc["id"])
            if not eligible or set(eligible) <= exclude:
                return None
            if account_id and account_id not in eligible:
                return None
            while True:
                raw = []
                for item in vault.list_accounts():
                    acc = vault.get_account(item["id"])
                    if not acc or not acc.get("enabled", True):
                        continue
                    if allowed_ids and acc["id"] not in allowed_ids:
                        continue
                    if acc["id"] in self.busy or acc["id"] in exclude:
                        continue
                    raw.append(acc)
                pick = None
                if account_id:
                    pick = next((a for a in raw if a["id"] == account_id), None)
                elif raw:
                    pick = min(
                        raw,
                        key=lambda a: (
                            a.get("ok") is False,
                            a.get("last_used_at") or 0,
                            a.get("created_at") or 0,
                        ),
                    )
                if pick:
                    self.busy.add(pick["id"])
                    vault.touch(pick)
                    return pick
                remaining = deadline - time.time()
                if remaining <= 0:
                    # Conta existe, mas está ocupada: 429 (tente de novo), não 409 (sem conta).
                    raise AccountsBusy(int(min(60, max(5, wait))))
                self.cond.wait(min(1.0, remaining))

    def release(self, account_id: str) -> None:
        with self.cond:
            self.busy.discard(account_id)
            self.cond.notify_all()


POOL = AccountPool()


class AccountAuthError(MuseAuthError):
    def __init__(self, account_id: str, message: str) -> None:
        super().__init__(message)
        self.account_id = account_id


def _acquire(account_id: str | None = None,
             exclude: set[str] | None = None,
             allowed: set[str] | None = None,
             wait: float = 300.0) -> dict[str, Any]:
    try:
        acc = POOL.acquire(account_id, exclude, wait=wait, allowed=allowed)
    except AccountsBusy as exc:
        raise HTTPException(
            status_code=429, detail="muse_accounts_busy",
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc
    if not acc:
        raise HTTPException(status_code=409, detail="no_muse_account_available")
    try:
        return _renew_account(acc)
    except MuseAuthError as exc:
        vault.mark(acc["id"], False, str(exc)[:300])
        POOL.release(acc["id"])
        raise AccountAuthError(acc["id"], str(exc)) from exc
    except Exception:
        POOL.release(acc["id"])
        raise


def _acquire_working(account_id: str | None = None,
                     allowed: set[str] | None = None,
                     wait: float = 300.0) -> dict[str, Any]:
    """Adquire uma conta que também passou pela renovação; tenta outra se preciso."""
    tried: set[str] = set()
    last: Exception | None = None
    for _ in range(2):
        try:
            return _acquire(account_id if not tried else None, exclude=tried,
                            allowed=allowed, wait=wait)
        except AccountAuthError as exc:
            tried.add(exc.account_id)
            last = exc
        except HTTPException:
            # Sem outra conta para tentar: mostra a causa real (401/429), não um 409 genérico.
            if last is not None:
                raise last from None
            raise
    if last is not None:
        raise last
    raise HTTPException(status_code=409, detail="no_muse_account_available")


def _run_with_failover(fn, account_id: str | None = None,
                       allowed: set[str] | None = None,
                       wait: float = 300.0,
                       on_start=None):
    """Executa fn(account) e, se a conta falhar, tenta outra uma vez."""
    tried: set[str] = set()
    last: Exception | None = None
    for _ in range(2):
        try:
            acc = _acquire(account_id if not tried else None, exclude=tried,
                           allowed=allowed, wait=wait)
        except AccountAuthError as exc:
            tried.add(exc.account_id)
            last = exc
            continue
        except HTTPException:
            if last is not None:
                raise last from None
            raise
        tried.add(acc["id"])
        try:
            if on_start:
                on_start(acc)
            result = fn(acc)
            vault.mark(acc["id"], True, "")
            _persist_result_cookies(acc["id"], result)
            vault.touch(acc)
            return result
        except MuseAuthError as exc:
            vault.mark(acc["id"], False, str(exc)[:300])
            last = exc
        except Exception as exc:  # noqa: BLE001
            vault.mark(acc["id"], True, f"erro: {str(exc)[:200]}")
            last = exc
        finally:
            POOL.release(acc["id"])
    if last is not None:
        raise last
    raise HTTPException(status_code=409, detail="no_muse_account_available")

app = FastAPI(title="Muse Router", version=VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_origin_regex=(
        r"^(chrome-extension://.*|moz-extension://.*|"
        r"http://(127\.0\.0\.1|localhost)(:\d+)?)$"
    ),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    # Clientes OpenAI leem {"error": {"message": ...}}; mantém /accounts simples.
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {
                "message": str(exc.detail),
                "type": "server_error" if exc.status_code >= 500 else "invalid_request_error",
                "code": exc.status_code,
            }},
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()",
    )
    if (
        request.url.path in ("/admin", "/donate")
        or request.url.path.startswith("/admin/")
        or request.url.path.startswith("/donate/")
    ):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; "
            "media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'"
        )
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def _token_from(authorization: str | None, x_api_key: str | None) -> str:
    token = (x_api_key or "").strip()
    if not token and authorization and authorization.startswith("Bearer "):
        token = authorization[7:].strip()
    return token


def require_key(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    token = _token_from(authorization, x_api_key)
    if API_KEY and token and hmac.compare_digest(token, API_KEY):
        request.state.api_key = {
            "name": "master", "master": True,
            "allowed_accounts": [], "models": [],
        }
        return
    if token:
        record = KEY_STORE.verify(token)
        if record:
            if record.get("rate_limited"):
                raise HTTPException(
                    status_code=429,
                    detail="api_key_rate_limit",
                    headers={"Retry-After": "60"},
                )
            request.state.api_key = record
            return
    if not API_KEY and not KEY_STORE.has_any():
        request.state.api_key = {
            "name": "local", "master": True,
            "allowed_accounts": [], "models": [],
        }
        return
    raise HTTPException(status_code=401, detail="invalid_api_key")


def require_import_key(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    """Importar cookies exige master key ou sessão do painel."""
    token = _token_from(authorization, x_api_key)
    if API_KEY and token and hmac.compare_digest(token, API_KEY):
        return
    if _verify_session(request.cookies.get(SESSION_COOKIE)):
        return
    if not API_KEY and not KEY_STORE.has_any():
        return
    raise HTTPException(status_code=401, detail="import_requires_master_key")


def _scope(request: Request) -> dict[str, Any]:
    return getattr(request.state, "api_key", {}) or {}


def _allowed_accounts(scope: dict[str, Any]) -> set[str] | None:
    values = scope.get("allowed_accounts") or []
    return set(values) if values else None


def _check_scope_accounts(allowed: set[str] | None) -> None:
    """Key presa a uma conta que foi reimportada (id novo) nunca acha a conta.

    Sem esta checagem a tarefa nasce, falha com 409 genérico e o painel não
    explica que o problema é o escopo da key.
    """
    if not allowed:
        return
    existentes = {a["id"] for a in vault.list_accounts()}
    if not (allowed & existentes):
        raise HTTPException(
            status_code=409,
            detail=(
                "api_key_account_scope_invalid: esta API key aponta para uma conta "
                "que não existe mais; edite a key no painel e selecione a conta atual"
            ),
        )


def _check_model(scope: dict[str, Any], capability: str) -> None:
    models = set(scope.get("models") or [])
    if models and capability not in models:
        raise HTTPException(status_code=403, detail="model_not_allowed_for_api_key")


def require_admin_or_key(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    token = _token_from(authorization, x_api_key)
    if API_KEY and token and hmac.compare_digest(token, API_KEY):
        return
    if not _verify_session(request.cookies.get(SESSION_COOKIE)):
        raise HTTPException(status_code=401, detail="admin_login_required")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if request.headers.get(CSRF_HEADER) != "1":
            raise HTTPException(status_code=403, detail="csrf_header_required")


class CookiePayload(BaseModel):
    provider: str = "muse"
    source: str = "muse-router-connector"
    version: str = "0.1.0"
    captured_at: str | None = None
    user_agent: str | None = None
    cookies: list[dict[str, Any]] = Field(default_factory=list)
    cookie_header: str | None = ""
    account: dict[str, Any] | None = None


class ChatMessage(BaseModel):
    role: str
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    function_call: dict[str, Any] | None = None


class ChatRequest(BaseModel):
    model: str = "muse-spark"
    messages: list[ChatMessage] = Field(default_factory=list)
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    user: str | None = None
    account_id: str | None = None
    session_id: str | None = None
    conversation_id: str | None = None
    thread_id: str | None = None
    metadata: dict[str, Any] | None = None
    tools: list[Any] | None = None
    tool_choice: Any = None
    parallel_tool_calls: bool | None = None
    response_format: dict[str, Any] | None = None
    stream_options: dict[str, Any] | None = None
    functions: list[Any] | None = None
    function_call: Any = None


class ResponsesRequest(BaseModel):
    model: str = "muse-spark"
    input: Any = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    account_id: str | None = None
    session_id: str | None = None
    conversation_id: str | None = None
    thread_id: str | None = None
    metadata: dict[str, Any] | None = None
    previous_response_id: str | None = None
    tools: list[Any] | None = None
    tool_choice: Any = None
    parallel_tool_calls: bool | None = None
    text: dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None


class AnthropicRequest(BaseModel):
    model: str = "muse-spark"
    max_tokens: int = 4096
    messages: list[dict[str, Any]] = Field(default_factory=list)
    system: Any = None
    stream: bool = False
    account_id: str | None = None
    metadata: dict[str, Any] | None = None
    session_id: str | None = None
    conversation_id: str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    response_format: dict[str, Any] | None = None


class ImageRequest(BaseModel):
    prompt: str = ""
    model: str = "muse-image"
    n: int = 1
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"
    images: list[Any] | None = None
    videos: list[Any] | None = None
    audios: list[Any] | None = None
    files: list[Any] | None = None
    reference_image: str | None = None
    image: str | None = None
    extra: str | None = None
    timeout: int | None = None
    account_id: str | None = None


class VideoRequest(BaseModel):
    prompt: str = ""
    model: str = "muse-video"
    duration: int | None = None
    seconds: int | None = None
    # edit: modifica o vídeo de referência sem continuar; extend: continua do fim.
    video_mode: str | None = None
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    images: list[Any] | None = None
    videos: list[Any] | None = None
    audios: list[Any] | None = None
    files: list[Any] | None = None
    reference_image: str | None = None
    image_url: str | None = None
    image: str | None = None
    extra: str | None = None
    timeout: int | None = None
    account_id: str | None = None


class AccountUpdate(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    proxy: Any = None
    clear_proxy: bool = False


class KeyCreate(BaseModel):
    name: str
    allowed_accounts: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    expires_at: int | None = None
    rate_limit_per_day: int = 0


class KeyUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    allowed_accounts: list[str] | None = None
    models: list[str] | None = None
    expires_at: int | None = None
    rate_limit_per_day: int | None = None


def require_anthropic_key(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> None:
    require_key(request, authorization, x_api_key)


def _content_text(content: str | list[dict[str, Any]] | None) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(x.get("text", "")) for x in content
            if isinstance(x, dict) and x.get("text")
        )
    return ""


def _block_image_ref(block: Any) -> str | None:
    """Extrai URL/data URL de um bloco de imagem (OpenAI/Anthropic/Responses)."""
    if not isinstance(block, dict):
        return None
    kind = str(block.get("type") or "").lower()
    if kind not in ("image_url", "input_image", "image"):
        return None
    if kind == "image":
        source = block.get("source")
        if isinstance(source, dict):
            stype = str(source.get("type") or "").lower()
            if stype == "base64" and source.get("data"):
                media = source.get("media_type") or "image/png"
                return f"data:{media};base64,{source['data']}"
            if source.get("url"):
                return str(source["url"]).strip()
        url = block.get("url")
        return str(url).strip() if isinstance(url, str) and url.strip() else None
    value = block.get("image_url") or block.get("url") or block.get("data")
    if isinstance(value, dict):
        value = value.get("url")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _latest_user_image_refs(messages: list[ChatMessage]) -> list[str]:
    """Imagens da última mensagem do usuário (para anexar no turno novo)."""
    for message in reversed(messages):
        if (message.role or "").strip().lower() != "user":
            continue
        content = message.content
        if not isinstance(content, list):
            return []
        refs: list[str] = []
        seen: set[str] = set()
        for block in content:
            ref = _block_image_ref(block)
            if ref and ref not in seen:
                seen.add(ref)
                refs.append(ref)
        return refs[:MAX_REFS]
    return []


def _anthropic_user_image_refs(raw_messages: list[dict[str, Any]]) -> list[str]:
    for message in reversed(raw_messages or []):
        if str(message.get("role") or "").strip().lower() != "user":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            return []
        refs: list[str] = []
        seen: set[str] = set()
        for block in content:
            ref = _block_image_ref(block)
            if ref and ref not in seen:
                seen.add(ref)
                refs.append(ref)
        return refs[:MAX_REFS]
    return []


def _format_tool_calls_for_prompt(tool_calls: Any) -> str:
    parts: list[str] = []
    for item in tool_calls or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or item.get("name") or "").strip()
        args = fn.get("arguments")
        if args is None:
            args = item.get("arguments", item.get("parameters", item.get("input", {})))
        if not isinstance(args, str):
            try:
                args = json.dumps(args, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                args = str(args)
        if name:
            parts.append(f"{name}({args})")
    return "; ".join(parts)


def _has_image_blocks(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    return any(isinstance(block, dict) and _block_image_ref(block) for block in content)


def prompt_from(messages: list[ChatMessage]) -> str:
    """Junta o histórico em um prompt (o router é stateless e pode trocar de conta)."""
    system: list[str] = []
    conversation: list[str] = []
    for m in messages:
        role = (m.role or "").strip().lower()
        text = _content_text(m.content).strip()
        if role in ("system", "developer"):
            if text:
                system.append(text)
            continue
        if role == "assistant":
            calls = _format_tool_calls_for_prompt(m.tool_calls)
            if not calls and isinstance(m.function_call, dict):
                calls = _format_tool_calls_for_prompt([m.function_call])
            if calls and text:
                conversation.append(f"Assistente:\n{text}\n[chamadas de ferramenta: {calls}]")
            elif calls:
                conversation.append(f"Assistente pediu ferramenta(s): {calls}")
            elif text:
                conversation.append(f"Assistente:\n{text}")
            continue
        if role in ("tool", "function"):
            label_parts = []
            if m.name:
                label_parts.append(f"ferramenta {m.name}")
            if m.tool_call_id:
                label_parts.append(f"id {m.tool_call_id}")
            suffix = f" ({', '.join(label_parts)})" if label_parts else ""
            conversation.append(f"Resultado da ferramenta{suffix}:\n{text or '(vazio)'}")
            continue
        if role == "user":
            if text:
                conversation.append(f"Usuário:\n{text}")
            elif _has_image_blocks(m.content):
                conversation.append("Usuário:\n[imagem anexada]")
    if len(conversation) == 1 and not system and conversation[0].startswith("Usuário:\n"):
        return conversation[0][len("Usuário:\n"):]
    parts: list[str] = []
    if system:
        parts.append("Contexto e instruções:\n" + "\n\n".join(system))
    parts.extend(conversation)
    return "\n\n".join(parts).strip()


SESSION_HEADERS = (
    "x-muse-session",
    "x-session-id",
    "x-conversation-id",
    "x-thread-id",
    "x-client-session-id",
    "x-chat-id",
)


def _hash_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _clean_session(value: Any) -> str:
    return re.sub(r"[^\w.:@+-]", "_", str(value or "").strip())[:200]


def _user_turns(messages: list[ChatMessage]) -> list[str]:
    return [
        _content_text(m.content).strip()
        for m in messages
        if (m.role or "").strip().lower() == "user"
        and _content_text(m.content).strip()
    ]


def _tool_result_turn(message: ChatMessage) -> str:
    text = _content_text(message.content).strip() or "(vazio)"
    parts: list[str] = []
    if message.name:
        parts.append(f"ferramenta {message.name}")
    if message.tool_call_id:
        parts.append(f"id {message.tool_call_id}")
    suffix = f" ({', '.join(parts)})" if parts else ""
    return f"[Resultado de ferramenta{suffix}]\n{text}"


def _input_turns(messages: list[ChatMessage]) -> list[str]:
    """Turnos que contam para o delta da thread: mensagens do usuário e resultados de ferramenta."""
    out: list[str] = []
    for message in messages:
        role = (message.role or "").strip().lower()
        if role == "user":
            text = _content_text(message.content).strip()
            if text:
                out.append(text)
            elif _has_image_blocks(message.content):
                out.append("[imagem anexada]")
        elif role in ("tool", "function"):
            out.append(_tool_result_turn(message))
    return out


def _last_non_system_role(messages: list[ChatMessage]) -> str:
    for message in reversed(messages):
        role = (message.role or "").strip().lower()
        if role in ("system", "developer"):
            continue
        return role
    return ""


def _has_tool_result(messages: list[ChatMessage]) -> bool:
    return any((m.role or "").strip().lower() in ("tool", "function") for m in messages)


def _session_from(request: Request, req: Any, messages: list[ChatMessage]) -> dict[str, Any]:
    """ID de sessão universal: header, campo padrão ou fallback pelo conteúdo."""
    for header in SESSION_HEADERS:
        value = request.headers.get(header)
        if value:
            return {"id": _clean_session(value), "explicit": True, "source": header}
    for attr in ("session_id", "conversation_id", "thread_id"):
        value = getattr(req, attr, None)
        if value:
            return {"id": _clean_session(value), "explicit": True, "source": attr}
    metadata = getattr(req, "metadata", None)
    if isinstance(metadata, dict):
        for name in ("session_id", "conversation_id", "thread_id"):
            if metadata.get(name):
                return {
                    "id": _clean_session(metadata[name]),
                    "explicit": True,
                    "source": f"metadata.{name}",
                }

    turns = _user_turns(messages)
    system = "\n\n".join(
        _content_text(m.content).strip()
        for m in messages
        if (m.role or "").strip().lower() in ("system", "developer")
        and _content_text(m.content).strip()
    )
    user_id = getattr(req, "user", None)
    if not user_id and isinstance(metadata, dict):
        user_id = metadata.get("user_id")
    first = turns[0] if turns else prompt_from(messages)
    fingerprint = _hash_text(system + "\n--\n" + first + "\n--\n" + str(user_id or ""))[:24]
    sid = f"auto:{fingerprint}"
    if user_id:
        sid = f"user:{_clean_session(user_id)}:{fingerprint}"
    return {"id": sid, "explicit": False, "source": "auto"}


def _key_id(scope: dict[str, Any]) -> str:
    return "master" if scope.get("master") else str(scope.get("id") or "master")


def _thread_for(key_id: str, session: dict[str, Any],
                allowed: set[str] | None) -> dict[str, Any] | None:
    record = THREAD_STORE.get(key_id, session["id"])
    if not record or not record.get("thread_url"):
        return None
    account_id = record.get("account_id")
    if allowed and account_id not in allowed:
        return None
    account = vault.get_account(account_id)
    if not account or not account.get("enabled", True):
        return None
    return record


def _prompt_for_thread(
    messages: list[ChatMessage],
    record: dict[str, Any] | None,
    session: dict[str, Any],
) -> tuple[str, list[str], str, bool]:
    """Decide se envia o histórico completo (thread nova) ou só o novo turno.

    `turns` inclui mensagens do usuário e resultados de ferramenta (role tool/function),
    para que o retorno de tool_calls continue a mesma thread e só envie o novo resultado.
    """
    full_prompt = prompt_from(messages)
    turns = _input_turns(messages)
    user_turns = _user_turns(messages)
    if user_turns:
        first_hash = _hash_text(user_turns[0])
    elif record and record.get("first_user_hash"):
        first_hash = record["first_user_hash"]
    else:
        first_hash = _hash_text(full_prompt)
    if not record or not record.get("thread_url"):
        return full_prompt, turns, first_hash, False

    count = int(record.get("user_count") or 0)
    same_first = first_hash == (record.get("first_user_hash") or "")
    if session.get("explicit"):
        if len(turns) > count:
            text = "\n\n".join(turns[count:])
        elif turns:
            text = turns[-1]
        else:
            text = full_prompt
        return text, turns, first_hash, True

    if same_first and len(turns) >= count:
        if len(turns) > count:
            text = "\n\n".join(turns[count:])
        elif turns:
            text = turns[-1]
        else:
            text = full_prompt
        return text, turns, first_hash, True
    return full_prompt, turns, first_hash, False


def _record_thread(
    key_id: str,
    session: dict[str, Any],
    account_id: str,
    result: dict[str, Any],
    turns: list[str],
    first_hash: str,
    user_count: int | None = None,
) -> None:
    url = result.get("thread_url") or ""
    if "/thread/" not in url or url.rstrip("/").endswith("/thread/new"):
        return
    THREAD_STORE.save(
        key_id,
        session["id"],
        account_id,
        url,
        user_count if user_count is not None else len(turns),
        first_hash,
        result.get("title") or "",
    )


def _next_thread_state(
    record: dict[str, Any] | None,
    session: dict[str, Any],
    turns: list[str],
    first_hash: str,
    same_thread: bool,
) -> tuple[int, str]:
    if record and same_thread:
        stored = int(record.get("user_count") or 0)
        if session.get("explicit") and len(turns) <= stored:
            count = stored + len(turns)
        else:
            count = max(stored, len(turns))
        return count, (record.get("first_user_hash") or first_hash)
    return len(turns), first_hash


def _session_headers(session: dict[str, Any], account_id: str,
                     thread_url: str | None = None) -> dict[str, str]:
    headers = {
        "X-Muse-Session": session["id"],
        "X-Muse-Account": account_id,
    }
    if thread_url:
        headers["X-Muse-Thread"] = thread_url
    return headers


def _run_session(fn, account_id: str | None = None,
                 allowed: set[str] | None = None):
    tried: set[str] = set()
    last: Exception | None = None
    for _ in range(1 if account_id else 2):
        try:
            acc = _acquire(account_id if not tried else None, exclude=tried, allowed=allowed)
        except AccountAuthError as exc:
            tried.add(exc.account_id)
            last = exc
            continue
        except HTTPException:
            if last is not None:
                raise last from None
            raise
        tried.add(acc["id"])
        try:
            result = fn(acc)
            vault.mark(acc["id"], True, "")
            _persist_result_cookies(acc["id"], result)
            vault.touch(acc)
            return result, acc
        except MuseAuthError as exc:
            vault.mark(acc["id"], False, str(exc)[:300])
            last = exc
        except Exception as exc:  # noqa: BLE001
            vault.mark(acc["id"], True, f"erro: {str(exc)[:200]}")
            last = exc
        finally:
            POOL.release(acc["id"])
    if last is not None:
        raise last
    raise HTTPException(status_code=409, detail="no_muse_account_available")


def _renew_account(account: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """Renova a sessão via /api/session e persiste cookies rotacionados.

    Feito no máximo a cada 10 min por conta; falhas de rede não bloqueiam o chat
    (o navegador ainda pode funcionar com a sessão atual).
    """
    if MODE != "playwright":
        return account
    account_id = account["id"]
    now = time.time()
    with _last_renew_lock:
        if not force and now - _last_renew.get(account_id, 0) < 600:
            return account
        _last_renew[account_id] = now
    try:
        sealed = vault.unseal(account)
        res = renew_session(sealed, wake_vm=True)
    except MuseAuthError:
        raise
    except Exception:
        return account
    if res.get("cookies"):
        updated = vault.update_cookies(
            account_id, res["cookies"], res.get("cookies_exp"),
        )
        if updated:
            return vault.get_account(account_id) or account
    return account


def _persist_result_cookies(account_id: str, result: dict[str, Any]) -> None:
    cookies = result.get("cookies")
    if cookies:
        try:
            vault.update_cookies(account_id, cookies, result.get("cookies_exp"))
        except Exception:
            pass


def _chunks(text: str, size: int = 24):
    for i in range(0, len(text), size):
        yield text[i:i + size]


def _sse(obj: dict[str, Any]) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _prepare_emulation(
    dialect: str,
    tools: Any,
    tool_choice: Any,
    response_format: Any,
    parallel_tool_calls: bool | None = None,
    id_prefix: str = "call_",
) -> dict[str, Any]:
    try:
        return make_tool_spec(
            tools, tool_choice, response_format, dialect,
            parallel_tool_calls=parallel_tool_calls, id_prefix=id_prefix,
        )
    except (ToolSpecError, ResponseFormatError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _emulated_result(
    account: dict[str, Any],
    prompt: str,
    thread_url: str | None,
    refs: list[str] | None,
    spec: dict[str, Any],
    turn_text: str,
    has_tool_result: bool,
) -> dict[str, Any]:
    def call_model(current_prompt: str, current_thread: str | None,
                   current_refs: list[Any], emulation: dict[str, Any]) -> dict[str, Any]:
        return client.complete(
            account, current_prompt,
            thread_url=current_thread,
            references=current_refs,
            emulation=emulation,
        )

    outcome, result = execute_emulated(
        call_model,
        account=account,
        prompt=prompt,
        thread_url=thread_url,
        references=refs,
        spec=spec,
        turn_text=turn_text,
        has_tool_result=has_tool_result,
    )
    wrapped = dict(result)
    wrapped["_emulation_outcome"] = outcome
    return wrapped


def _usage_for(result: dict[str, Any], prompt: str, output_text: str) -> dict[str, int]:
    usage = result.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    if prompt_tokens <= 0:
        prompt_tokens = max(1, len((prompt or "").split()))
    if completion_tokens <= 0:
        completion_tokens = max(1, len((output_text or "").split()))
    total = int(usage.get("total_tokens") or 0)
    if total <= 0:
        total = prompt_tokens + completion_tokens
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total,
    }


def _stream_usage_enabled(req: ChatRequest) -> bool:
    opts = req.stream_options
    return bool(isinstance(opts, dict) and opts.get("include_usage"))


def _turn_context(messages: list[ChatMessage], prompt: str) -> tuple[str, bool]:
    turns = _input_turns(messages)
    turn_text = turns[-1] if turns else prompt
    has_tool_result = _last_non_system_role(messages) in ("tool", "function")
    return turn_text, has_tool_result


def _responses_response_format(req: ResponsesRequest) -> dict[str, Any] | None:
    if isinstance(req.text, dict) and req.text.get("format") is not None:
        return req.text.get("format")
    return req.response_format


@app.get("/health")
def health() -> dict[str, Any]:
    accounts = vault.list_accounts()
    return {
        "ok": True,
        "service": "muse-router",
        "version": VERSION,
        "mode": MODE,
        "accounts": len(accounts),
        "authenticated": bool(API_KEY),
        "video_max_seconds": MAX_VIDEO_SECONDS,
        "one_tap_renewal": True,
    }


@app.post("/connect/muse/cookie", dependencies=[Depends(require_import_key)])
def connect_muse_cookie(payload: CookiePayload) -> dict[str, Any]:
    try:
        account = vault.save_account(payload.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "account": account}


@app.get("/accounts", dependencies=[Depends(require_admin_or_key)])
def list_accounts() -> dict[str, Any]:
    return {"ok": True, "accounts": vault.list_accounts()}


@app.delete("/accounts/{account_id}", dependencies=[Depends(require_admin_or_key)])
def delete_account(account_id: str) -> dict[str, Any]:
    if not vault.delete_account(account_id):
        raise HTTPException(status_code=404, detail="account_not_found")
    THREAD_STORE.delete_for_account(account_id)
    return {"ok": True}


@app.patch("/accounts/{account_id}", dependencies=[Depends(require_admin_or_key)])
def update_account(account_id: str, body: AccountUpdate) -> dict[str, Any]:
    account = vault.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="account_not_found")
    if body.label is not None or body.enabled is not None:
        vault.update_meta(account_id, label=body.label, enabled=body.enabled)
    if body.clear_proxy:
        vault.set_proxy(account_id, None)
    elif body.proxy is not None:
        vault.set_proxy(account_id, body.proxy)
    return {"ok": True, "account": vault.public(vault.get_account(account_id) or account)}


@app.post("/accounts/{account_id}/probe", dependencies=[Depends(require_admin_or_key)])
def probe_account(account_id: str) -> dict[str, Any]:
    account = vault.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="account_not_found")
    if MODE != "playwright":
        raise HTTPException(status_code=400, detail="probe_requires_playwright_mode")
    sealed = vault.unseal(account)
    try:
        result = client.probe(account, sealed)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True, "probe": result}


@app.post("/accounts/{account_id}/renew", dependencies=[Depends(require_admin_or_key)])
def renew_account(account_id: str) -> dict[str, Any]:
    account = vault.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="account_not_found")
    if MODE != "playwright":
        raise HTTPException(status_code=400, detail="renew_requires_playwright_mode")
    try:
        sealed = vault.unseal(account)
        res = renew_session(sealed, wake_vm=True)
    except MuseAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    if res.get("cookies"):
        vault.update_cookies(account_id, res["cookies"], res.get("cookies_exp"))
    return {
        "ok": bool(res.get("ok")),
        "status": res.get("status"),
        "vm_id": res.get("vm_id"),
        "vm_state": res.get("vm_state"),
        "wake_requested": res.get("wake_requested"),
        "one_tap_renewed": bool(res.get("one_tap_renewed")),
        "cookies_changed": bool(res.get("changed")),
        "account": vault.public(vault.get_account(account_id) or account),
    }


@app.post("/accounts/renew", dependencies=[Depends(require_admin_or_key)])
def renew_all_accounts() -> dict[str, Any]:
    if MODE != "playwright":
        raise HTTPException(status_code=400, detail="renew_requires_playwright_mode")
    results = []
    for account in vault.list_accounts():
        raw = vault.get_account(account["id"])
        if not raw:
            continue
        try:
            sealed = vault.unseal(raw)
            res = renew_session(sealed, wake_vm=True)
            if res.get("cookies"):
                vault.update_cookies(raw["id"], res["cookies"], res.get("cookies_exp"))
            results.append({"id": raw["id"], "ok": bool(res.get("ok")),
                            "status": res.get("status"), "vm_state": res.get("vm_state")})
        except Exception as e:  # noqa: BLE001
            results.append({"id": raw["id"], "ok": False, "error": str(e)})
    return {"ok": True, "results": results}


@app.get("/accounts/{account_id}/quota", dependencies=[Depends(require_admin_or_key)])
def account_quota(account_id: str) -> dict[str, Any]:
    account = vault.get_account(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="account_not_found")
    if MODE != "playwright":
        raise HTTPException(status_code=400, detail="quota_requires_playwright_mode")
    try:
        acc = POOL.acquire(account_id, wait=60)
    except AccountsBusy:
        raise HTTPException(status_code=409, detail="account_busy") from None
    if not acc:
        raise HTTPException(status_code=404, detail="account_not_found")
    try:
        sealed = vault.unseal(acc)
        quota = client.quota(acc, sealed)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="quota_error: " + str(e))
    finally:
        POOL.release(account_id)
    if quota.get("found"):
        vault.set_quota(account_id, quota)
    return {"ok": bool(quota.get("found")), "quota": quota}


@app.get("/v1/models")
def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": "muse-spark",
                "object": "model",
                "created": 0,
                "owned_by": "muse",
                "description": "Muse Spark — texto/código (chat, responses, messages; tool calling e JSON emulados)",
            },
            {
                "id": "muse-image",
                "object": "model",
                "created": 0,
                "owned_by": "muse",
                "description": "Muse Image — texto→imagem e edição com referências",
            },
            {
                "id": "muse-image-2.0",
                "object": "model",
                "created": 0,
                "owned_by": "muse",
                "description": "Muse Image 2 — alias oficial de muse-image",
            },
            {
                "id": "muse-video",
                "object": "model",
                "created": 0,
                "owned_by": "muse",
                "description": "Muse Video — 4–30s, 6 proporções, áudio sincronizado, edição/continuação",
            },
            {
                "id": "muse-video-2.0",
                "object": "model",
                "created": 0,
                "owned_by": "muse",
                "description": "Muse Video 2 — alias oficial de muse-video",
            },
        ],
    }


@app.post("/v1/chat/completions", dependencies=[Depends(require_key)])
def chat_completions(req: ChatRequest, request: Request, response: Response):
    if not req.messages:
        raise HTTPException(status_code=400, detail="messages_empty")
    scope = _scope(request)
    _check_model(scope, "muse-spark")
    allowed = _allowed_accounts(scope)
    key_id = _key_id(scope)
    spec = _prepare_emulation(
        "chat", req.tools, req.tool_choice, req.response_format,
        req.parallel_tool_calls, id_prefix="call_",
    )
    emulating = spec_is_active(spec)
    session = _session_from(request, req, req.messages)
    record = _thread_for(key_id, session, allowed)
    prompt, turns, first_hash, same_thread = _prompt_for_thread(req.messages, record, session)
    last_role = _last_non_system_role(req.messages)
    refs = _latest_user_image_refs(req.messages) if last_role == "user" else []
    if not prompt.strip():
        if refs or any((m.role or "").lower() == "user" for m in req.messages):
            prompt = "Analise a mensagem anexada."
        else:
            raise HTTPException(status_code=400, detail="empty_prompt")
    record_account = record["account_id"] if record and same_thread else None
    thread_url = record["thread_url"] if record and same_thread else None
    pin_allowed = {record_account} if record_account else allowed
    next_count, next_first = _next_thread_state(record, session, turns, first_hash, same_thread)
    model = "muse-spark"
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    client_prompt = compose_prompt(prompt, spec) if emulating else prompt
    turn_text, has_tool_result = _turn_context(req.messages, prompt)
    include_usage = _stream_usage_enabled(req)

    if req.stream:
        try:
            account = _acquire_working(
                record_account or req.account_id, allowed=pin_allowed,
            )
        except MuseAuthError as e:
            raise HTTPException(status_code=401, detail=str(e))

        def generate():
            try:
                yield _sse({
                    "id": cid, "object": "chat.completion.chunk", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                })
                if emulating:
                    result = _emulated_result(
                        account, client_prompt, thread_url, refs, spec,
                        turn_text, has_tool_result,
                    )
                    outcome = result.pop("_emulation_outcome", None) or {"kind": "text", "text": ""}
                    _record_thread(
                        key_id, session, account["id"], result, turns, next_first,
                        user_count=next_count,
                    )
                    _persist_result_cookies(account["id"], result)
                    vault.mark(account["id"], True, "")
                    vault.touch(account)
                    if outcome["kind"] == "tool_calls":
                        for index, call in enumerate(outcome["calls"]):
                            yield _sse({
                                "id": cid, "object": "chat.completion.chunk", "created": created,
                                "model": model,
                                "choices": [{
                                    "index": 0,
                                    "delta": {"tool_calls": [{
                                        "index": index,
                                        "id": call["id"],
                                        "type": "function",
                                        "function": {
                                            "name": call["function"]["name"],
                                            "arguments": "",
                                        },
                                    }]},
                                    "finish_reason": None,
                                }],
                            })
                            arguments = call["function"].get("arguments") or "{}"
                            for piece in _chunks(arguments, 32):
                                yield _sse({
                                    "id": cid, "object": "chat.completion.chunk",
                                    "created": created, "model": model,
                                    "choices": [{
                                        "index": 0,
                                        "delta": {"tool_calls": [{
                                            "index": index,
                                            "function": {"arguments": piece},
                                        }]},
                                        "finish_reason": None,
                                    }],
                                })
                        finish_reason = "tool_calls"
                        usage_text = " ".join(
                            call["function"].get("arguments") or ""
                            for call in outcome["calls"]
                        )
                    else:
                        text_out = outcome["text"]
                        for piece in _chunks(text_out, 24):
                            yield _sse({
                                "id": cid, "object": "chat.completion.chunk", "created": created,
                                "model": model,
                                "choices": [{
                                    "index": 0, "delta": {"content": piece},
                                    "finish_reason": None,
                                }],
                            })
                        finish_reason = "stop"
                        usage_text = text_out
                    usage = _usage_for(result, client_prompt, usage_text)
                    yield _sse({
                        "id": cid, "object": "chat.completion.chunk", "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                    })
                    if include_usage:
                        yield _sse({
                            "id": cid, "object": "chat.completion.chunk",
                            "created": created, "model": model,
                            "choices": [], "usage": usage,
                        })
                    yield "data: [DONE]\n\n"
                    return

                streamed = ""
                for delta in client.stream(
                    account, client_prompt, thread_url=thread_url, references=refs,
                ):
                    streamed += delta
                    yield _sse({
                        "id": cid, "object": "chat.completion.chunk", "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}],
                    })
                result = getattr(client, "last_result", None) or {}
                _record_thread(
                    key_id, session, account["id"], result, turns, next_first,
                    user_count=next_count,
                )
                _persist_result_cookies(account["id"], result)
                vault.mark(account["id"], True, "")
                vault.touch(account)
                yield _sse({
                    "id": cid, "object": "chat.completion.chunk", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                })
                if include_usage:
                    yield _sse({
                        "id": cid, "object": "chat.completion.chunk",
                        "created": created, "model": model,
                        "choices": [],
                        "usage": _usage_for(result, client_prompt, streamed),
                    })
                yield "data: [DONE]\n\n"
            except Exception as e:  # noqa: BLE001
                if isinstance(e, EmulationError):
                    vault.mark(account["id"], True, f"erro: {str(e)[:200]}")
                else:
                    vault.mark(account["id"], False, str(e)[:200])
                yield _sse({"error": {"message": str(e), "type": "server_error", "code": 502}})
                yield "data: [DONE]\n\n"
            finally:
                POOL.release(account["id"])

        headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **_session_headers(session, account["id"], thread_url),
        }
        return StreamingResponse(generate(), media_type="text/event-stream", headers=headers)

    try:
        if emulating:
            result, account = _run_session(
                lambda a: _emulated_result(
                    a, client_prompt, thread_url, refs, spec, turn_text, has_tool_result,
                ),
                account_id=record_account,
                allowed=pin_allowed,
            )
        else:
            result, account = _run_session(
                lambda a: client.complete(a, client_prompt, thread_url=thread_url, references=refs),
                account_id=record_account,
                allowed=pin_allowed,
            )
    except MuseAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except HTTPException:
        raise
    except EmulationError as e:
        raise HTTPException(status_code=502, detail="emulation_error: " + str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="muse_client_error: " + str(e))

    outcome = result.pop("_emulation_outcome", None)
    _record_thread(
        key_id, session, account["id"], result, turns, next_first,
        user_count=next_count,
    )
    response.headers.update(_session_headers(session, account["id"], result.get("thread_url")))
    if outcome and outcome.get("kind") == "tool_calls":
        calls = outcome["calls"]
        usage = _usage_for(
            result, client_prompt,
            " ".join(call["function"].get("arguments") or "" for call in calls),
        )
        return {
            "id": cid,
            "object": "chat.completion",
            "created": created,
            "model": req.model or model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": None, "tool_calls": calls},
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": usage,
        }
    text = outcome["text"] if outcome else result.get("text", "")
    usage = _usage_for(result, client_prompt, text)
    return {
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": req.model or model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": usage,
    }


def _stringify_tool_output(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                if item.get("type") == "image" or "image_url" in item:
                    parts.append("[imagem]")
                elif item.get("text") is not None:
                    parts.append(str(item.get("text")))
                elif item.get("content") is not None:
                    parts.append(_stringify_tool_output(item.get("content")))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        if value.get("text") is not None:
            return str(value.get("text"))
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    messages: list[ChatMessage] = []
    if req.instructions:
        messages.append(ChatMessage(role="system", content=req.instructions))
    inp = req.input
    if isinstance(inp, str):
        messages.append(ChatMessage(role="user", content=inp))
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                messages.append(ChatMessage(role="user", content=item))
                continue
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "").lower()
            if kind == "function_call":
                call_id = str(item.get("call_id") or item.get("id") or ("call_" + uuid.uuid4().hex[:24]))
                args = item.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args if args is not None else {}, ensure_ascii=False)
                messages.append(ChatMessage(role="assistant", content=None, tool_calls=[{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": str(item.get("name") or ""), "arguments": args},
                }]))
                continue
            if kind == "function_call_output":
                messages.append(ChatMessage(
                    role="tool",
                    content=_stringify_tool_output(item.get("output")),
                    tool_call_id=str(item.get("call_id") or item.get("id") or ""),
                    name=item.get("name"),
                ))
                continue
            if kind == "reasoning":
                continue
            if item.get("role"):
                messages.append(ChatMessage(role=str(item["role"]), content=item.get("content")))
            elif kind == "input_text":
                messages.append(ChatMessage(role="user", content=item.get("text")))
            elif kind in ("input_image", "image_url"):
                messages.append(ChatMessage(role="user", content=[item]))
    return messages


def _responses_prompt(req: ResponsesRequest) -> str:
    return prompt_from(_responses_messages(req))


def _anthropic_messages(req: AnthropicRequest) -> list[ChatMessage]:
    messages: list[ChatMessage] = []
    system = req.system
    if isinstance(system, list):
        system = "\n".join(
            str(b.get("text", "")) for b in system
            if isinstance(b, dict) and b.get("text")
        )
    if system:
        messages.append(ChatMessage(role="system", content=str(system)))
    for m in req.messages:
        role = str(m.get("role") or "user").strip().lower()
        content = m.get("content")
        if role == "assistant":
            if isinstance(content, list):
                texts: list[str] = []
                calls: list[dict[str, Any]] = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    kind = str(block.get("type") or "text").lower()
                    if kind == "text":
                        text = str(block.get("text") or "")
                        if text:
                            texts.append(text)
                    elif kind == "tool_use":
                        args = block.get("input")
                        if not isinstance(args, str):
                            args = json.dumps(args if args is not None else {}, ensure_ascii=False)
                        calls.append({
                            "id": str(block.get("id") or ("call_" + uuid.uuid4().hex[:24])),
                            "type": "function",
                            "function": {"name": str(block.get("name") or ""), "arguments": args},
                        })
                text = "\n".join(texts).strip()
                if calls:
                    messages.append(ChatMessage(role="assistant", content=text or None, tool_calls=calls))
                elif text:
                    messages.append(ChatMessage(role="assistant", content=text))
            elif content is not None:
                messages.append(ChatMessage(role="assistant", content=str(content)))
            continue
        if role == "user" and isinstance(content, list):
            texts = []
            tool_messages: list[ChatMessage] = []
            had_image = False
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = str(block.get("type") or "text").lower()
                if kind == "text":
                    text = str(block.get("text") or "")
                    if text:
                        texts.append(text)
                elif kind == "image":
                    had_image = True
                elif kind == "tool_result":
                    out = _stringify_tool_output(block.get("content"))
                    if block.get("is_error"):
                        out = "[erro da ferramenta] " + out
                    tool_messages.append(ChatMessage(
                        role="tool",
                        content=out,
                        tool_call_id=str(block.get("tool_use_id") or ""),
                    ))
            if texts:
                messages.append(ChatMessage(role="user", content="\n".join(texts)))
            elif had_image:
                messages.append(ChatMessage(role="user", content="[imagem anexada]"))
            messages.extend(tool_messages)
            continue
        if content is not None:
            messages.append(ChatMessage(
                role=role,
                content=content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
            ))
    return messages


def _anthropic_prompt(req: AnthropicRequest) -> str:
    return prompt_from(_anthropic_messages(req))


def _responses_object(
    cid: str, model: str, text: str, usage: dict[str, int],
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    output: list[dict[str, Any]] = []
    if tool_calls:
        for call in tool_calls:
            call_id = str(call.get("id") or ("call_" + uuid.uuid4().hex[:24]))
            item_id = "fc_" + call_id.split("_", 1)[-1]
            fn = call.get("function") or {}
            output.append({
                "type": "function_call",
                "id": item_id,
                "call_id": call_id,
                "name": str(fn.get("name") or ""),
                "arguments": str(fn.get("arguments") or "{}"),
                "status": "completed",
            })
    else:
        output.append({
            "type": "message",
            "id": "msg_" + cid.split("_", 1)[-1],
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        })
    return {
        "id": cid,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": output,
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
            "total_tokens": usage["total_tokens"],
        },
    }


def _responses_sse(event: str, payload: dict[str, Any]) -> str:
    return "event: " + event + "\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


@app.post("/v1/responses", dependencies=[Depends(require_key)])
def responses_api(req: ResponsesRequest, request: Request, response: Response):
    messages = _responses_messages(req)
    if not messages:
        raise HTTPException(status_code=400, detail="input_empty")
    scope = _scope(request)
    _check_model(scope, "muse-spark")
    allowed = _allowed_accounts(scope)
    key_id = _key_id(scope)
    spec = _prepare_emulation(
        "responses", req.tools, req.tool_choice, _responses_response_format(req),
        req.parallel_tool_calls, id_prefix="call_",
    )
    emulating = spec_is_active(spec)
    session = _session_from(request, req, messages)
    if req.previous_response_id and not session.get("explicit"):
        mapped = THREAD_STORE.session_for_response(req.previous_response_id, key_id)
        if mapped:
            session = {
                "id": mapped,
                "explicit": True,
                "source": "previous_response_id",
            }
    record = _thread_for(key_id, session, allowed)
    prompt, turns, first_hash, same_thread = _prompt_for_thread(messages, record, session)
    last_role = _last_non_system_role(messages)
    refs = _latest_user_image_refs(messages) if last_role == "user" else []
    if not prompt.strip():
        if refs or any((m.role or "").lower() == "user" for m in messages):
            prompt = "Analise a mensagem anexada."
        else:
            raise HTTPException(status_code=400, detail="input_empty")
    record_account = record["account_id"] if record and same_thread else None
    thread_url = record["thread_url"] if record and same_thread else None
    pin_allowed = {record_account} if record_account else allowed
    next_count, next_first = _next_thread_state(record, session, turns, first_hash, same_thread)
    model = "muse-spark"
    cid = "resp_" + uuid.uuid4().hex[:24]
    client_prompt = compose_prompt(prompt, spec) if emulating else prompt
    turn_text, has_tool_result = _turn_context(messages, prompt)

    if req.stream:
        try:
            account = _acquire_working(
                record_account or req.account_id, allowed=pin_allowed,
            )
        except MuseAuthError as e:
            raise HTTPException(status_code=401, detail=str(e))

        def generate():
            item_id = "msg_" + cid.split("_", 1)[-1]
            try:
                yield _responses_sse("response.created", {
                    "type": "response.created",
                    "response": {
                        "id": cid, "object": "response", "status": "in_progress",
                        "model": model, "output": [],
                    },
                })
                if emulating:
                    result = _emulated_result(
                        account, client_prompt, thread_url, refs, spec,
                        turn_text, has_tool_result,
                    )
                    outcome = result.pop("_emulation_outcome", None) or {"kind": "text", "text": ""}
                    _record_thread(
                        key_id, session, account["id"], result, turns, next_first,
                        user_count=next_count,
                    )
                    THREAD_STORE.remember_response(cid, key_id, session["id"])
                    _persist_result_cookies(account["id"], result)
                    vault.mark(account["id"], True, "")
                    vault.touch(account)
                    if outcome["kind"] == "tool_calls":
                        calls = outcome["calls"]
                        for index, call in enumerate(calls):
                            call_id = str(call["id"])
                            call_item_id = "fc_" + call_id.split("_", 1)[-1]
                            name = str(call["function"]["name"])
                            arguments = str(call["function"]["arguments"])
                            yield _responses_sse("response.output_item.added", {
                                "type": "response.output_item.added",
                                "output_index": index,
                                "item": {
                                    "type": "function_call", "id": call_item_id,
                                    "call_id": call_id, "name": name,
                                    "arguments": "", "status": "in_progress",
                                },
                            })
                            for piece in _chunks(arguments, 32):
                                yield _responses_sse("response.function_call_arguments.delta", {
                                    "type": "response.function_call_arguments.delta",
                                    "item_id": call_item_id,
                                    "output_index": index,
                                    "delta": piece,
                                })
                            yield _responses_sse("response.function_call_arguments.done", {
                                "type": "response.function_call_arguments.done",
                                "item_id": call_item_id,
                                "output_index": index,
                                "arguments": arguments,
                            })
                            yield _responses_sse("response.output_item.done", {
                                "type": "response.output_item.done",
                                "output_index": index,
                                "item": {
                                    "type": "function_call", "id": call_item_id,
                                    "call_id": call_id, "name": name,
                                    "arguments": arguments, "status": "completed",
                                },
                            })
                        usage = _usage_for(
                            result, client_prompt,
                            " ".join(c["function"].get("arguments") or "" for c in calls),
                        )
                        final = _responses_object(cid, model, "", usage, tool_calls=calls)
                        yield _responses_sse("response.completed", {
                            "type": "response.completed", "response": final,
                        })
                        return
                    text_out = outcome["text"]
                    yield _responses_sse("response.output_item.added", {
                        "type": "response.output_item.added", "output_index": 0,
                        "item": {
                            "type": "message", "id": item_id, "status": "in_progress",
                            "role": "assistant", "content": [],
                        },
                    })
                    yield _responses_sse("response.content_part.added", {
                        "type": "response.content_part.added", "item_id": item_id,
                        "output_index": 0, "content_index": 0,
                        "part": {"type": "output_text", "text": "", "annotations": []},
                    })
                    for piece in _chunks(text_out, 24):
                        yield _responses_sse("response.output_text.delta", {
                            "type": "response.output_text.delta", "item_id": item_id,
                            "output_index": 0, "content_index": 0, "delta": piece,
                        })
                    yield _responses_sse("response.output_text.done", {
                        "type": "response.output_text.done", "item_id": item_id,
                        "output_index": 0, "content_index": 0, "text": text_out,
                    })
                    yield _responses_sse("response.content_part.done", {
                        "type": "response.content_part.done", "item_id": item_id,
                        "output_index": 0, "content_index": 0,
                        "part": {"type": "output_text", "text": text_out, "annotations": []},
                    })
                    yield _responses_sse("response.output_item.done", {
                        "type": "response.output_item.done", "output_index": 0,
                        "item": {
                            "type": "message", "id": item_id, "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text_out, "annotations": []}],
                        },
                    })
                    usage = _usage_for(result, client_prompt, text_out)
                    final = _responses_object(cid, model, text_out, usage)
                    yield _responses_sse("response.completed", {
                        "type": "response.completed", "response": final,
                    })
                    return

                yield _responses_sse("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {
                        "type": "message", "id": item_id, "status": "in_progress",
                        "role": "assistant", "content": [],
                    },
                })
                yield _responses_sse("response.content_part.added", {
                    "type": "response.content_part.added", "item_id": item_id,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                })
                text = ""
                for delta in client.stream(
                    account, client_prompt, thread_url=thread_url, references=refs,
                ):
                    text += delta
                    yield _responses_sse("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": item_id,
                        "output_index": 0, "content_index": 0, "delta": delta,
                    })
                result = getattr(client, "last_result", None) or {}
                _record_thread(
                    key_id, session, account["id"], result, turns, next_first,
                    user_count=next_count,
                )
                THREAD_STORE.remember_response(cid, key_id, session["id"])
                _persist_result_cookies(account["id"], result)
                vault.mark(account["id"], True, "")
                vault.touch(account)
                yield _responses_sse("response.output_text.done", {
                    "type": "response.output_text.done", "item_id": item_id,
                    "output_index": 0, "content_index": 0, "text": text,
                })
                usage = _usage_for(result, client_prompt, text)
                final = _responses_object(cid, model, text, usage)
                yield _responses_sse("response.completed", {
                    "type": "response.completed", "response": final,
                })
            except Exception as e:  # noqa: BLE001
                if isinstance(e, EmulationError):
                    vault.mark(account["id"], True, f"erro: {str(e)[:200]}")
                else:
                    vault.mark(account["id"], False, str(e)[:200])
                yield _responses_sse("error", {"type": "error", "message": str(e)})
            finally:
                POOL.release(account["id"])

        headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **_session_headers(session, account["id"], thread_url),
        }
        return StreamingResponse(generate(), media_type="text/event-stream", headers=headers)

    try:
        if emulating:
            result, account = _run_session(
                lambda a: _emulated_result(
                    a, client_prompt, thread_url, refs, spec, turn_text, has_tool_result,
                ),
                account_id=record_account,
                allowed=pin_allowed,
            )
        else:
            result, account = _run_session(
                lambda a: client.complete(a, client_prompt, thread_url=thread_url, references=refs),
                account_id=record_account,
                allowed=pin_allowed,
            )
    except MuseAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except HTTPException:
        raise
    except EmulationError as e:
        raise HTTPException(status_code=502, detail="emulation_error: " + str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="muse_client_error: " + str(e))

    outcome = result.pop("_emulation_outcome", None)
    _record_thread(
        key_id, session, account["id"], result, turns, next_first,
        user_count=next_count,
    )
    THREAD_STORE.remember_response(cid, key_id, session["id"])
    response.headers.update(_session_headers(session, account["id"], result.get("thread_url")))
    if outcome and outcome.get("kind") == "tool_calls":
        calls = outcome["calls"]
        usage = _usage_for(
            result, client_prompt,
            " ".join(call["function"].get("arguments") or "" for call in calls),
        )
        return _responses_object(cid, model, "", usage, tool_calls=calls)
    text = outcome["text"] if outcome else result.get("text", "")
    usage = _usage_for(result, client_prompt, text)
    return _responses_object(cid, model, text, usage)


@app.post("/v1/messages", dependencies=[Depends(require_anthropic_key)])
def anthropic_messages(req: AnthropicRequest, request: Request, response: Response):
    messages = _anthropic_messages(req)
    if not messages:
        raise HTTPException(status_code=400, detail="messages_empty")
    scope = _scope(request)
    _check_model(scope, "muse-spark")
    allowed = _allowed_accounts(scope)
    key_id = _key_id(scope)
    spec = _prepare_emulation(
        "anthropic", req.tools, req.tool_choice, req.response_format,
        None, id_prefix="toolu_",
    )
    emulating = spec_is_active(spec)
    session = _session_from(request, req, messages)
    record = _thread_for(key_id, session, allowed)
    prompt, turns, first_hash, same_thread = _prompt_for_thread(messages, record, session)
    refs = _anthropic_user_image_refs(req.messages)
    if not prompt.strip():
        if refs or any((m.role or "").lower() == "user" for m in messages):
            prompt = "Analise a mensagem anexada."
        else:
            raise HTTPException(status_code=400, detail="messages_empty")
    record_account = record["account_id"] if record and same_thread else None
    thread_url = record["thread_url"] if record and same_thread else None
    pin_allowed = {record_account} if record_account else allowed
    next_count, next_first = _next_thread_state(record, session, turns, first_hash, same_thread)
    model = "muse-spark"
    cid = "msg_" + uuid.uuid4().hex[:24]
    client_prompt = compose_prompt(prompt, spec) if emulating else prompt
    turn_text, has_tool_result = _turn_context(messages, prompt)

    def _tool_use_blocks(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for call in calls:
            fn = call.get("function") or {}
            raw = fn.get("arguments") or "{}"
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:  # noqa: BLE001
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            blocks.append({
                "type": "tool_use",
                "id": str(call.get("id") or ("toolu_" + uuid.uuid4().hex[:24])),
                "name": str(fn.get("name") or ""),
                "input": parsed,
            })
        return blocks

    if req.stream:
        try:
            account = _acquire_working(
                record_account or req.account_id, allowed=pin_allowed,
            )
        except MuseAuthError as e:
            raise HTTPException(status_code=401, detail=str(e))

        def generate():
            try:
                yield "event: message_start\ndata: " + json.dumps({
                    "type": "message_start",
                    "message": {"id": cid, "type": "message", "role": "assistant",
                                "model": model, "content": [], "stop_reason": None,
                                "stop_sequence": None,
                                "usage": {"input_tokens": 0, "output_tokens": 0}},
                }, ensure_ascii=False) + "\n\n"
                if emulating:
                    result = _emulated_result(
                        account, client_prompt, thread_url, refs, spec,
                        turn_text, has_tool_result,
                    )
                    outcome = result.pop("_emulation_outcome", None) or {"kind": "text", "text": ""}
                    _record_thread(
                        key_id, session, account["id"], result, turns, next_first,
                        user_count=next_count,
                    )
                    _persist_result_cookies(account["id"], result)
                    vault.mark(account["id"], True, "")
                    vault.touch(account)
                    if outcome["kind"] == "tool_calls":
                        calls = outcome["calls"]
                        for index, call in enumerate(calls):
                            block = _tool_use_blocks([call])[0]
                            yield "event: content_block_start\ndata: " + json.dumps({
                                "type": "content_block_start", "index": index,
                                "content_block": {
                                    "type": "tool_use", "id": block["id"],
                                    "name": block["name"], "input": {},
                                },
                            }, ensure_ascii=False) + "\n\n"
                            arguments = str((call.get("function") or {}).get("arguments") or "{}")
                            for piece in _chunks(arguments, 32):
                                yield "event: content_block_delta\ndata: " + json.dumps({
                                    "type": "content_block_delta", "index": index,
                                    "delta": {"type": "input_json_delta", "partial_json": piece},
                                }, ensure_ascii=False) + "\n\n"
                            yield "event: content_block_stop\ndata: " + json.dumps({
                                "type": "content_block_stop", "index": index,
                            }, ensure_ascii=False) + "\n\n"
                        stop_reason = "tool_use"
                        usage_text = " ".join(
                            str((c.get("function") or {}).get("arguments") or "")
                            for c in calls
                        )
                    else:
                        text_out = outcome["text"]
                        yield "event: content_block_start\ndata: " + json.dumps({
                            "type": "content_block_start", "index": 0,
                            "content_block": {"type": "text", "text": ""},
                        }, ensure_ascii=False) + "\n\n"
                        for piece in _chunks(text_out, 24):
                            yield "event: content_block_delta\ndata: " + json.dumps({
                                "type": "content_block_delta", "index": 0,
                                "delta": {"type": "text_delta", "text": piece},
                            }, ensure_ascii=False) + "\n\n"
                        yield "event: content_block_stop\ndata: " + json.dumps({
                            "type": "content_block_stop", "index": 0,
                        }, ensure_ascii=False) + "\n\n"
                        stop_reason = "end_turn"
                        usage_text = text_out
                    usage = _usage_for(result, client_prompt, usage_text)
                    yield "event: message_delta\ndata: " + json.dumps({
                        "type": "message_delta",
                        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                        "usage": {"output_tokens": usage["completion_tokens"]},
                    }, ensure_ascii=False) + "\n\n"
                    yield "event: message_stop\ndata: " + json.dumps(
                        {"type": "message_stop"}, ensure_ascii=False) + "\n\n"
                    return

                yield "event: content_block_start\ndata: " + json.dumps({
                    "type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }, ensure_ascii=False) + "\n\n"
                text = ""
                for delta in client.stream(
                    account, client_prompt, thread_url=thread_url, references=refs,
                ):
                    text += delta
                    yield "event: content_block_delta\ndata: " + json.dumps({
                        "type": "content_block_delta", "index": 0,
                        "delta": {"type": "text_delta", "text": delta},
                    }, ensure_ascii=False) + "\n\n"
                result = getattr(client, "last_result", None) or {}
                _record_thread(
                    key_id, session, account["id"], result, turns, next_first,
                    user_count=next_count,
                )
                _persist_result_cookies(account["id"], result)
                vault.mark(account["id"], True, "")
                vault.touch(account)
                yield "event: content_block_stop\ndata: " + json.dumps({
                    "type": "content_block_stop", "index": 0}, ensure_ascii=False) + "\n\n"
                usage = _usage_for(result, client_prompt, text)
                yield "event: message_delta\ndata: " + json.dumps({
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": usage["completion_tokens"]},
                }, ensure_ascii=False) + "\n\n"
                yield "event: message_stop\ndata: " + json.dumps(
                    {"type": "message_stop"}, ensure_ascii=False) + "\n\n"
            except Exception as e:  # noqa: BLE001
                if isinstance(e, EmulationError):
                    vault.mark(account["id"], True, f"erro: {str(e)[:200]}")
                else:
                    vault.mark(account["id"], False, str(e)[:200])
                yield "event: error\ndata: " + json.dumps(
                    {"type": "error", "error": {"type": "api_error", "message": str(e)}},
                    ensure_ascii=False) + "\n\n"
            finally:
                POOL.release(account["id"])

        headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **_session_headers(session, account["id"], thread_url),
        }
        return StreamingResponse(generate(), media_type="text/event-stream", headers=headers)

    try:
        if emulating:
            result, account = _run_session(
                lambda a: _emulated_result(
                    a, client_prompt, thread_url, refs, spec, turn_text, has_tool_result,
                ),
                account_id=record_account,
                allowed=pin_allowed,
            )
        else:
            result, account = _run_session(
                lambda a: client.complete(a, client_prompt, thread_url=thread_url, references=refs),
                account_id=record_account,
                allowed=pin_allowed,
            )
    except MuseAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except HTTPException:
        raise
    except EmulationError as e:
        raise HTTPException(status_code=502, detail="emulation_error: " + str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="muse_client_error: " + str(e))

    outcome = result.pop("_emulation_outcome", None)
    _record_thread(
        key_id, session, account["id"], result, turns, next_first,
        user_count=next_count,
    )
    response.headers.update(_session_headers(session, account["id"], result.get("thread_url")))
    usage = result.get("usage") or {}
    if outcome and outcome.get("kind") == "tool_calls":
        calls = outcome["calls"]
        blocks = _tool_use_blocks(calls)
        usage_obj = _usage_for(
            result, client_prompt,
            " ".join(str((c.get("function") or {}).get("arguments") or "") for c in calls),
        )
        return {
            "id": cid,
            "type": "message",
            "role": "assistant",
            "model": req.model or model,
            "content": blocks,
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {
                "input_tokens": usage_obj["prompt_tokens"],
                "output_tokens": usage_obj["completion_tokens"],
            },
        }
    text = outcome["text"] if outcome else result.get("text", "")
    usage_obj = _usage_for(result, client_prompt, text)
    return {
        "id": cid,
        "type": "message",
        "role": "assistant",
        "model": req.model or model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage_obj["prompt_tokens"],
            "output_tokens": usage_obj["completion_tokens"],
        },
    }


PUBLIC_BASE = os.environ.get("MUSE_ROUTER_PUBLIC_BASE", "http://127.0.0.1:8787").rstrip("/")
TASKS_FILE = DATA_DIR / "tasks.json"
TASKS: dict[str, dict[str, Any]] = {}
TASKS_LOCK = threading.Lock()


def _load_tasks() -> None:
    try:
        if TASKS_FILE.exists():
            TASKS.update(json.loads(TASKS_FILE.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001
        pass


def _save_tasks() -> None:
    try:
        TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = TASKS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(TASKS, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(TASKS_FILE)
    except Exception:  # noqa: BLE001
        pass


_load_tasks()


def _media_url(name: str) -> str:
    return f"{PUBLIC_BASE}/v1/media/{name}"


def _ref_value(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (
            value.get("image_url") or value.get("video_url") or value.get("audio_url")
            or value.get("file_url") or value.get("url") or value.get("b64_json")
            or value.get("data")
        )
        if isinstance(candidate, dict):
            candidate = candidate.get("url")
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


def _reference_list(req) -> list[Any]:
    """Lista referências na ordem images (ou legado) → videos → audios → files."""
    refs: list[Any] = []
    legacy = next(
        (v for v in (_ref_value(req.reference_image), _ref_value(getattr(req, "image_url", None)),
                     _ref_value(req.image)) if v),
        None,
    )
    if legacy and getattr(req, "images", None):
        raise HTTPException(status_code=400, detail="use images OU reference_image, não ambos")
    if legacy:
        refs.append(legacy)
    elif getattr(req, "images", None) is not None:
        if not isinstance(req.images, list):
            raise HTTPException(status_code=400, detail="images deve ser um array")
        refs.extend(req.images)
    for field in ("videos", "audios", "files"):
        values = getattr(req, field, None)
        if values is not None:
            if not isinstance(values, list):
                raise HTTPException(status_code=400, detail=f"{field} deve ser um array")
            refs.extend(values)
    refs = [_ref_value(v) or v for v in refs]
    if len(refs) > MAX_REFS:
        raise HTTPException(status_code=400, detail=f"no máximo {MAX_REFS} referências")
    return refs


def _reference_kind(mime: str) -> str:
    head = (mime or "").split("/", 1)[0].lower()
    return head if head in ("image", "video", "audio") else "document"


def _prepare_references(refs: list[Any]) -> tuple[list[str], list[str]]:
    """Valida/baixa referências e devolve data URLs + tipos (image/video/audio/document)."""
    prepared: list[str] = []
    kinds: list[str] = []
    total = 0
    for index, ref in enumerate(refs, 1):
        value = _ref_value(ref)
        if not value:
            raise HTTPException(status_code=400, detail=f"referência {index} inválida")
        try:
            data, mime = normalize_reference(value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"referência {index}: {exc}") from None
        if len(data) > MAX_REF_BYTES:
            raise HTTPException(status_code=400, detail=f"referência {index} maior que 40 MiB")
        total += len(data)
        if total > MAX_REF_TOTAL:
            raise HTTPException(status_code=400, detail="referências somam mais de 100 MiB")
        mime = (mime or "").split(";", 1)[0].strip().lower() or "application/octet-stream"
        if mime in ("application/octet-stream", "binary/octet-stream", ""):
            # normalize_reference já usa sniff quando não há MIME; aqui fica seguro.
            mime = "image/png" if data.startswith(b"\x89PNG") else mime
        b64 = base64.b64encode(data).decode("ascii")
        prepared.append(f"data:{mime};base64,{b64}")
        kinds.append(_reference_kind(mime))
    return prepared, kinds


_KIND_LABELS = {"image": "imagem", "video": "vídeo", "audio": "áudio", "document": "documento"}
_KIND_PLURALS = {"image": "imagens", "video": "vídeos", "audio": "áudios", "document": "documentos"}
_KIND_TAGS = {"image": "Image", "video": "Video", "audio": "Audio"}
_REFERENCE_TOKEN = re.compile(
    r"@(?:Image|Imagem|Video|Vídeo|Audio|Áudio)\d+|\[(?:图|imagem|vídeo|video|áudio|audio|documento)\d+\]",
    re.I,
)


def _describe_kinds(kinds: list[str]) -> str:
    parts = []
    for kind in ("image", "video", "audio", "document"):
        count = kinds.count(kind)
        if not count:
            continue
        label = _KIND_LABELS[kind] if count == 1 else _KIND_PLURALS[kind]
        parts.append(f"{count} {label}")
    return ", ".join(parts)


def _reference_legend(kinds: list[str]) -> str:
    counters: dict[str, int] = {}
    parts = []
    for index, kind in enumerate(kinds, 1):
        counters[kind] = counters.get(kind, 0) + 1
        tag = _KIND_TAGS.get(kind)
        label = f"@{tag}{counters[kind]}" if tag else f"[{kind}{counters[kind]}]"
        parts.append(f"{label} é o anexo {index} ({_KIND_LABELS[kind]})")
    return "legenda dos anexos: " + ", ".join(parts)


def _aspect_sentence(value: str | None) -> str:
    v = (value or "").strip().lower()
    if any(k in v for k in ("9:16", "9/16", "portrait", "vertical", "retrato", "720x1280", "1080x1920")):
        return "Proporção estritamente 9:16 vertical (retrato), preenchendo a tela, sem barras pretas."
    if any(k in v for k in ("16:9", "16/9", "landscape", "horizontal", "paisagem", "1280x720", "1920x1080")):
        return "Proporção 16:9 horizontal (paisagem)."
    if any(k in v for k in ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema")):
        return "Proporção 21:9 ultrawide horizontal (cinematográfica)."
    if any(k in v for k in ("1:1", "square", "quadrada", "1024x1024")):
        return "Proporção 1:1 quadrada."
    if any(k in v for k in ("4:3", "4/3")):
        return "Proporção 4:3 horizontal."
    if any(k in v for k in ("3:4", "3/4")):
        return "Proporção 3:4 vertical."
    if value:
        return f"Proporção {value}."
    return ""


# Muse Video 2: 4–30s, 6 proporções (21:9, 16:9, 4:3, 1:1, 3:4, 9:16).
_VIDEO_RATIOS = {"21:9": 21 / 9, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0, "3:4": 3 / 4, "9:16": 9 / 16}
_RATIO_WORDS = {
    "9:16": ("9:16", "9/16", "portrait", "vertical", "retrato", "竖屏", "720x1280", "1080x1920"),
    "16:9": ("16:9", "16/9", "landscape", "horizontal", "paisagem", "横屏", "1280x720", "1920x1080"),
    "21:9": ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema", "超宽"),
    "1:1": ("1:1", "1/1", "square", "quadrad", "正方形", "1024x1024"),
    "4:3": ("4:3", "4/3"),
    "3:4": ("3:4", "3/4"),
}
_VIDEO_RATIO_TEXT = {
    "21:9": ("21:9 ultrawide horizontal (cinematográfico)", "21:9 ultra-wide cinematic landscape video, proporção ~2.33:1, nunca vertical"),
    "16:9": ("16:9 horizontal (widescreen)", "16:9 widescreen landscape video"),
    "9:16": ("9:16 vertical para celular (tela cheia)", "9:16 vertical portrait video, 720x1280, sem barras laterais"),
    "4:3": ("4:3 horizontal", "4:3 landscape video, mais largo que alto, nunca vertical nem 16:9"),
    "1:1": ("1:1 quadrado", "1:1 square video, largura igual à altura, nunca horizontal nem vertical"),
    "3:4": ("3:4 vertical", "3:4 portrait video, um pouco mais alto que largo, nunca 16:9 nem 9:16"),
}


def _video_ratio(aspect_ratio: str | None, size: str | None) -> str | None:
    for text in ((aspect_ratio or "").strip().lower(), (size or "").strip().lower()):
        if not text:
            continue
        for ratio in ("21:9", "16:9", "9:16", "4:3", "3:4", "1:1"):
            if any(word in text for word in _RATIO_WORDS[ratio]):
                return ratio
        match = re.match(r"^(\d+(?:\.\d+)?)\s*[x×*:/]\s*(\d+(?:\.\d+)?)$", text)
        if match and float(match.group(2)) > 0:
            value = float(match.group(1)) / float(match.group(2))
            return min(_VIDEO_RATIOS, key=lambda k: abs(_VIDEO_RATIOS[k] - value))
    return None


def _video_mode_instruction(mode: str | None, kinds: list[str]) -> str:
    if "video" not in kinds:
        return ""
    value = (mode or "").strip().lower()
    if value in ("edit", "restyle", "editar", "edição", "edicao"):
        return (
            "Esta é uma edição de vídeo: edite @Video1 ([vídeo1]) diretamente, "
            "NÃO continue o vídeo a partir do fim (Edit @Video1, do not continue it); "
            "siga as instruções abaixo mantendo cena, ação, câmera e ritmo de @Video1"
        )
    if value in ("extend", "continue", "continuar", "estender", "prorrogar"):
        return (
            "Esta é uma continuação de vídeo: continue exatamente do último quadro de "
            "@Video1 ([vídeo1]) (Continue seamlessly from the end of @Video1), mantendo "
            "personagens, roupa, cenário, luz e som; não repita o que já aparece em @Video1"
        )
    return ""


def _videos_first(refs: list[str], kinds: list[str]) -> tuple[list[str], list[str]]:
    order = sorted(range(len(refs)), key=lambda i: 0 if kinds[i] == "video" else 1)
    return [refs[i] for i in order], [kinds[i] for i in order]


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_ZH_META_STRIP_RE = re.compile(
    r"【画面文字规则】[^\n]*|台词只用声音说出来|"
    r"(?:全片)?(?:无|没有|零|禁止|不要|不出现|不含)[^，,。；;！？!?\n]{0,14}"
    r"(?:台词|对白|旁白|画外音|口播|人声|说话)",
    re.I,
)
_ZH_SPEECH_CUE_RE = re.compile(
    r"\{[^}\n]{0,80}(?:说|喊|道|问|答|念|讲|唱|叹|画外音|旁白)[：:]?\s*[^}]*[\u4e00-\u9fff][^}]*\}|"
    r"(?:说|喊|道|问|讲|念|画外音|旁白|口播|台词|对白|配音)[：:]?\s*[“\"「][^”\"」\n]*[\u4e00-\u9fff][^”\"」\n]*[”\"」]|"
    r"(?:口播|旁白|画外音|配音|念白|解说)(?:[：:\s]|用中文|女声|男声|说|讲|念)|"
    r"用中文[^。！？!?\n]{0,24}(?:说|讲|念|喊|口播)",
    re.I,
)


def _needs_chinese_speech_segmentation(user_prompt: str, duration: int) -> bool:
    if duration <= 20 or not user_prompt or not _CJK_CHAR_RE.search(user_prompt):
        return False
    cleaned = _ZH_META_STRIP_RE.sub(" ", user_prompt)
    return bool(_ZH_SPEECH_CUE_RE.search(cleaned))


def _build_image_prompt(req: ImageRequest, kinds: list[str] | None = None) -> str:
    kinds = list(kinds or [])
    has_ref = bool(kinds)
    if has_ref and any(k != "image" for k in kinds):
        parts = [
            f"Com base nos materiais de referência que enviei agora ({_describe_kinds(kinds)}; "
            f"{_reference_legend(kinds)}; use somente estes anexos; a finalidade de cada um "
            f"está na descrição) gere/edite uma imagem: {req.prompt.strip()}"
        ]
    elif has_ref and _REFERENCE_TOKEN.search(req.prompt or ""):
        parts = [
            f"Com base nas imagens de referência que enviei agora ({_reference_legend(kinds)}) "
            f"gere/edite uma imagem: {req.prompt.strip()}"
        ]
    elif has_ref:
        parts = [f"Com base nas imagens de referência que enviei agora, gere/edite uma imagem: {req.prompt.strip()}"]
    else:
        parts = [
            "Crie uma imagem totalmente nova a partir da descrição abaixo "
            "(não há referência anexada; não procure imagens no histórico nem peça "
            f"arquivos ao usuário): {req.prompt.strip()}"
        ]
    aspect = _aspect_sentence(req.aspect_ratio or req.size)
    if aspect:
        parts.append(aspect)
    if has_ref and "image" in kinds:
        parts.append(
            "Imagem limpa: remova textos, marcas d'água, assinaturas e logotipos "
            "da referência quando não fizerem parte do pedido."
        )
    parts.append(
        "Entrega direta: gere e entregue a imagem final em uma única resposta, "
        "sem parar para perguntar, pedir confirmação ou oferecer opções."
    )
    if req.extra:
        parts.append(req.extra.strip())
    return "\n".join(p for p in parts if p)


def _build_video_prompt(req: VideoRequest, kinds: list[str] | None = None) -> str:
    kinds = list(kinds or [])
    has_ref = bool(kinds)
    duration = int(req.duration or 6)
    ratio = _video_ratio(req.aspect_ratio, req.size)
    user_prompt = (req.prompt or "").strip()

    if any(k != "image" for k in kinds):
        reference_instruction = (
            f"Com base nos materiais de referência que enviei agora ({_describe_kinds(kinds)}; "
            f"{_reference_legend(kinds)}; use somente estes anexos, nunca materiais do histórico; "
            "a finalidade de cada um está na descrição)"
        )
    elif has_ref and _REFERENCE_TOKEN.search(user_prompt):
        reference_instruction = (
            f"Com base nas imagens de referência que enviei agora ({_reference_legend(kinds)}; "
            "use cada imagem conforme a descrição, sem forçar a primeira como quadro 0; "
            "só use a primeira como referência inicial se nada for especificado; "
            "não use imagens do histórico)"
        )
    elif len(kinds) > 1:
        reference_instruction = (
            f"Com base nas {len(kinds)} imagens de referência que enviei agora (use a primeira "
            "como quadro inicial principal e as demais como referência de sujeito, cenário e estilo; "
            "não use imagens do histórico nem outras imagens)"
        )
    elif has_ref:
        reference_instruction = (
            "Use a imagem de referência que enviei agora como primeiro quadro "
            "(use somente esta imagem recém-anexada; nunca imagens do histórico)"
        )
    else:
        reference_instruction = (
            "Crie um vídeo totalmente novo (não há referência anexada; não use imagens "
            "do histórico nem peça arquivos ao usuário)"
        )

    mode_note = _video_mode_instruction(req.video_mode, kinds)
    if mode_note:
        reference_instruction = f"{reference_instruction}; {mode_note}"

    if ratio and ratio in _VIDEO_RATIO_TEXT:
        desc, en = _VIDEO_RATIO_TEXT[ratio]
        header = (
            f"{reference_instruction}: gere um vídeo {desc} "
            f"({en}; duração exatamente {duration} segundos): {user_prompt}"
        )
    else:
        header = (
            f"{reference_instruction}: gere um vídeo de duração exatamente "
            f"{duration} segundos: {user_prompt}"
        )
    parts = [header]
    if _needs_chinese_speech_segmentation(user_prompt, duration):
        first = duration // 2
        second = duration - first
        parts.append(
            f"Regra obrigatória para fala em chinês em vídeo longo: o vídeo tem {duration}s e "
            "tem falas/off em chinês; acima de 18–20s de uma vez o Muse Video 2 embaralha a "
            f"pronúncia. Divida internamente em 2–3 segmentos de 10–15s (soma {duration}s, "
            f"ex.: {first}s+{second}s) no sandbox, gere cada trecho com sua fala e junte com "
            "ffmpeg em um único vídeo final de mesma resolução e áudio; entregue só o vídeo final."
        )
    parts.append(
        "Canal: use o canal interno (built-in) do Muse e entregue o vídeo diretamente; "
        "não pergunte se pode usar o canal interno nem fique aguardando confirmação. "
        "Execução direta: gere e entregue o vídeo completo sem parar para perguntar, "
        "pedir confirmação, revisar roteiro ou oferecer opções."
    )
    if req.resolution:
        parts.append(f"Qualidade/resolução: {req.resolution}.")
    if req.extra:
        parts.append(req.extra.strip())
    return "\n".join(p for p in parts if p)


def _image_response(req: ImageRequest, res: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "revised_prompt": req.prompt,
        "url": _media_url(res["filename"]),
        "kind": res.get("kind") or "image",
        "bytes": res.get("size"),
        "width": res.get("w"),
        "height": res.get("h"),
    }
    if req.response_format == "b64_json":
        item["b64_json"] = base64.b64encode(Path(res["path"]).read_bytes()).decode("ascii")
        item.pop("url", None)
    return {"created": int(time.time()), "data": [item]}


def _run_media(prompt: str, kind: str, timeout: int, refs: list[Any],
               account_id: str | None,
               allowed: set[str] | None = None,
               wait: float = 300.0,
               on_start=None,
               on_stage=None) -> dict[str, Any]:
    try:
        return _run_with_failover(
            lambda acc: client.generate(
                acc, prompt, expect=kind, references=refs, timeout=timeout,
                on_stage=on_stage,
            ),
            account_id,
            allowed=allowed,
            wait=wait,
            on_start=on_start,
        )
    except MuseAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="muse_media_error: " + str(exc)) from exc


@app.post("/v1/images/generations", dependencies=[Depends(require_key)])
def images_generations(req: ImageRequest, request: Request):
    if not req.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt_empty")
    scope = _scope(request)
    _check_model(scope, "muse-image")
    allowed = _allowed_accounts(scope)
    _check_scope_accounts(allowed)
    refs = _reference_list(req)
    prepared, kinds = _prepare_references(refs) if refs else ([], [])
    prompt = _build_image_prompt(req, kinds)
    timeout = int(req.timeout or 240)
    data = []
    for _ in range(max(1, min(req.n, 4))):
        res = _run_media(prompt, "image", timeout, prepared, req.account_id, allowed=allowed)
        data.append(_image_response(req, res)["data"][0])
    return {"created": int(time.time()), "data": data}


def _create_image_task(req: ImageRequest, prompt: str, refs: list[Any],
                       allowed: set[str] | None = None,
                       key_id: str | None = None) -> dict[str, Any]:
    task_id = "task_" + uuid.uuid4().hex[:20]
    task = {
        "id": task_id,
        "task_id": task_id,
        "object": "image.task",
        "kind": "image",
        "status": "queued",
        "progress": 0,
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
        "prompt": req.prompt,
        "key_id": key_id,
    }
    with TASKS_LOCK:
        TASKS[task_id] = task
        _save_tasks()

    def worker():
        with TASKS_LOCK:
            TASKS[task_id].update(status="processing", progress=15, updated_at=int(time.time()))
            _save_tasks()
        try:
            res = _run_media(
                prompt, "image", int(req.timeout or 240), refs, req.account_id,
                allowed=allowed, wait=MEDIA_QUEUE_WAIT,
            )
            item = _image_response(req, res)["data"][0]
            with TASKS_LOCK:
                TASKS[task_id].update(
                    status="completed", progress=100, updated_at=int(time.time()),
                    result=item, data=[item],
                )
                _save_tasks()
        except Exception as exc:  # noqa: BLE001
            with TASKS_LOCK:
                TASKS[task_id].update(
                    status="failed", updated_at=int(time.time()), error=str(exc),
                )
                _save_tasks()

    threading.Thread(target=worker, daemon=True).start()
    return task


@app.post("/v1/images/tasks", dependencies=[Depends(require_key)], status_code=202)
def create_image_task(req: ImageRequest, request: Request):
    if not req.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt_empty")
    scope = _scope(request)
    _check_model(scope, "muse-image")
    allowed = _allowed_accounts(scope)
    _check_scope_accounts(allowed)
    key_id = None if scope.get("master") else scope.get("id")
    refs = _reference_list(req)
    prepared, kinds = _prepare_references(refs) if refs else ([], [])
    prompt = _build_image_prompt(req, kinds)
    task = _create_image_task(req, prompt, prepared, allowed=allowed, key_id=key_id)
    return {k: task[k] for k in ("id", "task_id", "object", "status", "progress", "created_at")}


@app.get("/v1/images/tasks/{task_id}", dependencies=[Depends(require_key)])
def get_image_task(task_id: str, request: Request):
    scope = _scope(request)
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task or task.get("kind") != "image":
            raise HTTPException(status_code=404, detail="task_not_found")
        if not scope.get("master") and task.get("key_id") != scope.get("id"):
            raise HTTPException(status_code=404, detail="task_not_found")
        out = dict(task)
    if out.get("status") == "completed":
        out["progress"] = 100
    return out


@app.post("/v1/images/edits", dependencies=[Depends(require_key)])
async def images_edits(request: Request):
    content_type = request.headers.get("content-type", "").lower()
    prompt = ""
    model = "muse-image"
    size = None
    aspect_ratio = None
    response_format = "url"
    timeout = None
    account_id = None
    refs: list[Any] = []
    scope = _scope(request)
    _check_model(scope, "muse-image")
    allowed = _allowed_accounts(scope)
    _check_scope_accounts(allowed)

    if "multipart/form-data" in content_type:
        form = await request.form(max_files=MAX_REFS, max_fields=20)
        prompt = str(form.get("prompt") or "")
        model = str(form.get("model") or "muse-image")
        size = form.get("size")
        aspect_ratio = form.get("aspect_ratio")
        response_format = str(form.get("response_format") or "url")
        account_id = form.get("account_id")
        try:
            timeout = int(form.get("timeout")) if form.get("timeout") else None
        except (TypeError, ValueError):
            timeout = None
        for name in ("image", "image[]"):
            for upload in form.getlist(name):
                if hasattr(upload, "read"):
                    content = await upload.read()
                    mime = (getattr(upload, "content_type", "") or "image/png").split(";")[0]
                    refs.append(f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}")
                elif isinstance(upload, str) and upload.strip():
                    refs.append(upload.strip())
    else:
        body = await request.json()
        prompt = str(body.get("prompt") or "")
        model = str(body.get("model") or "muse-image")
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio")
        response_format = str(body.get("response_format") or "url")
        timeout = body.get("timeout")
        account_id = body.get("account_id")
        raw = body.get("images")
        if raw is not None:
            if not isinstance(raw, list):
                raise HTTPException(status_code=400, detail="images deve ser um array")
            refs.extend(raw)
        for legacy in (body.get("reference_image"), body.get("image")):
            if legacy:
                refs.append(legacy)

    if len(refs) > MAX_REFS:
        raise HTTPException(status_code=400, detail=f"no máximo {MAX_REFS} referências")
    if not refs:
        raise HTTPException(status_code=400, detail="imagem de referência obrigatória")
    if not prompt.strip():
        prompt = "Use a imagem de referência para criar uma nova imagem."

    req = ImageRequest(
        prompt=prompt, model=model, size=size, aspect_ratio=aspect_ratio,
        response_format=response_format, timeout=timeout, account_id=account_id,
    )
    prepared, kinds = _prepare_references(refs)
    res = await asyncio.to_thread(
        _run_media, _build_image_prompt(req, kinds), "image",
        int(timeout or 240), prepared, account_id, allowed,
    )
    return _image_response(req, res)


def _error_text(exc: Exception) -> str:
    """Erro legível para a tarefa: mantém o código HTTP quando houver."""
    if isinstance(exc, HTTPException):
        return f"{exc.status_code} {exc.detail}"
    return f"{type(exc).__name__}: {exc}"


def _create_video_task(prompt: str, refs: list[Any], timeout: int,
                       account_id: str | None,
                       allowed: set[str] | None = None,
                       key_id: str | None = None) -> dict[str, Any]:
    task_id = "task_" + uuid.uuid4().hex[:20]
    task = {
        "id": task_id,
        "task_id": task_id,
        "object": "video.task",
        "kind": "video",
        "status": "queued",
        "progress": 5,
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
        "prompt": prompt,
        "key_id": key_id,
        "status_detail": "Aguardando a conta do muse.ai ficar livre",
    }
    with TASKS_LOCK:
        TASKS[task_id] = task
        _save_tasks()

    def iniciou(acc):
        with TASKS_LOCK:
            TASKS[task_id].update(
                status="processing", progress=25, updated_at=int(time.time()),
                status_detail="Gerando no muse.ai",
            )
            _save_tasks()

    progresso = {
        "abrindo o muse.ai": 28,
        "enviando prompt": 35,
        "aguardando vídeo": 45,
        "aguardando imagem": 45,
        "imagem detectada": 65,
        "vídeo detectado": 65,
        "vídeo detectado na rede": 70,
        "vídeo detectado na resposta": 70,
        "abrindo o player do vídeo": 55,
        "baixando arquivo": 85,
        "arquivo baixado": 95,
    }

    def etapa(mensagem):
        with TASKS_LOCK:
            tarefa = TASKS.get(task_id)
            if not tarefa or tarefa.get("status") == "failed":
                return
            tarefa.update(
                status="processing",
                progress=max(int(tarefa.get("progress") or 0),
                             progresso.get(mensagem, 25)),
                status_detail=mensagem,
                updated_at=int(time.time()),
            )
            _save_tasks()

    def worker():
        try:
            res = _run_media(
                prompt, "video", timeout, refs, account_id, allowed=allowed,
                wait=MEDIA_QUEUE_WAIT, on_start=iniciou, on_stage=etapa,
            )
            url = _media_url(res["filename"])
            with TASKS_LOCK:
                TASKS[task_id].update(
                    status="completed", progress=100, updated_at=int(time.time()),
                    status_detail="Pronto", url=url, video={"url": url},
                    result={"url": url, "filename": res["filename"],
                            "bytes": res["size"], "kind": res["kind"],
                            "width": res.get("w"), "height": res.get("h")},
                )
                _save_tasks()
        except Exception as exc:  # noqa: BLE001
            with TASKS_LOCK:
                TASKS[task_id].update(
                    status="failed", updated_at=int(time.time()),
                    error=_error_text(exc),
                    status_detail="Falhou",
                )
                _save_tasks()

    threading.Thread(target=worker, daemon=True).start()
    return task


def _video_duration(req: VideoRequest) -> int:
    raw_value = req.duration if req.duration is not None else req.seconds
    try:
        duration = int(raw_value) if raw_value else 6
    except (TypeError, ValueError):
        duration = 6
    if duration <= 0:
        duration = 6
    if duration > MAX_VIDEO_SECONDS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"muse_video_max_duration: o Muse Video 2 gera clipes de até "
                f"{MAX_VIDEO_SECONDS}s (mínimo {VIDEO_MIN_SECONDS}s); reduza a duração "
                "ou divida em partes"
            ),
        )
    return max(VIDEO_MIN_SECONDS, duration)


def _default_video_timeout(duration: int) -> int:
    if duration <= 12:
        return 420
    if duration <= 20:
        return 600
    return 840


@app.post("/v1/videos", dependencies=[Depends(require_key)])
@app.post("/v1/videos/generations", dependencies=[Depends(require_key)])
def create_video(req: VideoRequest, request: Request):
    if not req.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt_empty")
    scope = _scope(request)
    _check_model(scope, "muse-video")
    allowed = _allowed_accounts(scope)
    _check_scope_accounts(allowed)
    key_id = None if scope.get("master") else scope.get("id")
    refs = _reference_list(req)
    prepared, kinds = _prepare_references(refs) if refs else ([], [])
    if (req.video_mode or "").strip().lower() in ("edit", "restyle", "editar", "edição", "edicao"):
        prepared, kinds = _videos_first(prepared, kinds)
    req.duration = _video_duration(req)
    prompt = _build_video_prompt(req, kinds)
    timeout = int(req.timeout or _default_video_timeout(req.duration))
    task = _create_video_task(
        prompt, prepared, timeout, req.account_id,
        allowed=allowed, key_id=key_id,
    )
    return {k: task[k] for k in (
        "id", "task_id", "object", "status", "progress", "status_detail", "created_at",
    )}


@app.get("/v1/videos/{task_id}", dependencies=[Depends(require_key)])
@app.get("/v1/videos/generations/{task_id}", dependencies=[Depends(require_key)])
def get_video(task_id: str, request: Request):
    scope = _scope(request)
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="task_not_found")
        if not scope.get("master") and task.get("key_id") != scope.get("id"):
            raise HTTPException(status_code=404, detail="task_not_found")
        out = dict(task)
    if out.get("status") == "completed":
        out["progress"] = 100
        url = out.get("url") or (out.get("result") or {}).get("url")
        if url:
            out["url"] = url
            out.setdefault("video", {"url": url})
    return out


@app.get("/v1/videos/{task_id}/content", dependencies=[Depends(require_key)])
@app.head("/v1/videos/{task_id}/content", dependencies=[Depends(require_key)])
def get_video_content(task_id: str, request: Request):
    scope = _scope(request)
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="task_not_found")
        if not scope.get("master") and task.get("key_id") != scope.get("id"):
            raise HTTPException(status_code=404, detail="task_not_found")
        result = dict(task.get("result") or {})
    name = os.path.basename(str(result.get("filename") or ""))
    path = MEDIA_DIR / name if name else None
    if not path or not path.is_file():
        raise HTTPException(status_code=404, detail="video_not_ready")
    return FileResponse(path, media_type="video/mp4", filename=name,
                        headers={"Cache-Control": "private, no-store"})


@app.get("/v1/media/{name}")
def get_media(name: str):
    import mimetypes

    safe = os.path.basename(name)
    path = MEDIA_DIR / safe
    if not path.is_file():
        raise HTTPException(status_code=404, detail="media_not_found")
    media_type = mimetypes.guess_type(safe)[0]
    if not media_type or media_type == "application/octet-stream":
        media_type = {
            ".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg", ".gif": "image/gif", ".avif": "image/avif",
            ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
            ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
        }.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media_type,
                        headers={"Cache-Control": "private, max-age=3600"})


ADMIN_HTML = BASE_DIR / "admin.html"
ADMIN_CSS = BASE_DIR / "admin.css"
ADMIN_JS = BASE_DIR / "admin.js"


class AdminLogin(BaseModel):
    password: str


class PasswordChange(BaseModel):
    current: str
    new: str


class ApiKeyAction(BaseModel):
    action: str


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    try:
        return ADMIN_HTML.read_text(encoding="utf-8")
    except OSError:
        return HTMLResponse("<h1>admin.html não encontrado</h1>", status_code=500)


@app.get("/admin/assets/{asset}")
def admin_asset(asset: str):
    if asset == "admin.css":
        return FileResponse(ADMIN_CSS, media_type="text/css")
    if asset == "admin.js":
        return FileResponse(ADMIN_JS, media_type="application/javascript")
    if asset == "logo.svg":
        return FileResponse(BASE_DIR / "logo.svg", media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="asset_not_found")


@app.post("/admin/login")
def admin_login(body: AdminLogin, request: Request, response: Response):
    ip = request.client.host if request.client else "local"
    _login_rate_check(ip)
    if not hmac.compare_digest(body.password, ADMIN_PASSWORD):
        _audit("login_fail", ip)
        raise HTTPException(status_code=401, detail="senha_incorreta")
    with _LOGIN_LOCK:
        _LOGIN_ATTEMPTS.pop(ip, None)
    expires = int(time.time()) + SESSION_TTL
    response.set_cookie(
        SESSION_COOKIE,
        _session_token(expires),
        max_age=SESSION_TTL,
        httponly=True,
        samesite="strict",
        secure=_is_https(request),
        path="/",
    )
    _audit("login_ok", ip)
    return {"ok": True, "expires_at": expires}


@app.post("/admin/logout")
def admin_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.post("/admin/password", dependencies=[Depends(require_admin_or_key)])
def admin_change_password(body: PasswordChange):
    global ADMIN_PASSWORD
    if not hmac.compare_digest(body.current, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="senha_atual_incorreta")
    if len(body.new) < 8:
        raise HTTPException(status_code=400, detail="nova_senha_muito_curta")
    try:
        ADMIN_PASSWORD_FILE.write_text(body.new, encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"nao consegui salvar: {exc}")
    ADMIN_PASSWORD = body.new
    _audit("password_change")
    return {"ok": True}


@app.post("/admin/api-key", dependencies=[Depends(require_admin_or_key)])
def admin_api_key(body: ApiKeyAction):
    global API_KEY
    if body.action == "generate":
        key = "sk-muse-" + secrets.token_hex(24)
        try:
            API_KEY_FILE.write_text(key, encoding="utf-8")
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"nao consegui salvar: {exc}")
        API_KEY = key
        _audit("api_key_generate")
        return {"ok": True, "api_key": key}
    if body.action == "disable":
        try:
            API_KEY_FILE.write_text("", encoding="utf-8")
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"nao consegui salvar: {exc}")
        API_KEY = ""
        _audit("api_key_disable")
        return {"ok": True, "api_key": ""}
    raise HTTPException(status_code=400, detail="acao_invalida")


class LoginBrowserStart(BaseModel):
    label: str = ""


@app.get("/admin/login-browser/sessions", dependencies=[Depends(require_admin_or_key)])
def login_browser_sessions() -> dict[str, Any]:
    return {"ok": True, "sessions": LOGIN_MANAGER.list_public()}


@app.post("/admin/login-browser/start", dependencies=[Depends(require_admin_or_key)])
async def login_browser_start(body: LoginBrowserStart | None = None) -> dict[str, Any]:
    label = body.label if body else ""
    try:
        session = await LOGIN_MANAGER.start(label)
    except RuntimeError as exc:
        _audit("login_browser_failed", str(exc)[:200])
        raise HTTPException(status_code=503, detail=str(exc) or "navegador_indisponivel")
    _audit("login_browser_start", session.label[:80] or session.id)
    return {
        "ok": True,
        "session": session.public(),
        "ticket": session.ticket,
        "ws_path": f"/admin/login-browser/{session.id}/ws",
    }


@app.post("/admin/login-browser/{session_id}/complete", dependencies=[Depends(require_admin_or_key)])
async def login_browser_complete(session_id: str) -> dict[str, Any]:
    session = await LOGIN_MANAGER.complete_now(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="sessao_inexistente")
    return {"ok": True, "session": session.public()}


@app.post("/admin/login-browser/{session_id}/cancel", dependencies=[Depends(require_admin_or_key)])
async def login_browser_cancel(session_id: str) -> dict[str, Any]:
    if not await LOGIN_MANAGER.cancel(session_id):
        raise HTTPException(status_code=404, detail="sessao_inexistente")
    return {"ok": True}


@app.websocket("/admin/login-browser/{session_id}/ws")
async def login_browser_ws(websocket: WebSocket, session_id: str, ticket: str = "") -> None:
    if not _verify_session(websocket.cookies.get(SESSION_COOKIE)):
        await websocket.close(code=4401)
        return
    session = LOGIN_MANAGER.get(session_id)
    if session is None or not ticket or not hmac.compare_digest(ticket, session.ticket):
        await websocket.close(code=4403)
        return
    await websocket.accept()
    queue = session.subscribe()

    async def sender() -> None:
        while True:
            kind, payload = await queue.get()
            if kind == "frame":
                await websocket.send_bytes(payload)
            elif kind == "json":
                await websocket.send_json(payload)
            else:
                await websocket.send_json({
                    "type": "closed",
                    "status": session.status,
                    "error": session.error,
                    "account": session.account if session.status == "connected" else None,
                })
                return

    async def receiver() -> None:
        while True:
            raw = await websocket.receive()
            if raw.get("type") == "websocket.disconnect":
                return
            text = raw.get("text")
            if not text or len(text) > 65536:
                continue
            try:
                message = json.loads(text)
            except ValueError:
                continue
            if isinstance(message, dict):
                await LOGIN_MANAGER.handle_input(session_id, message)

    try:
        hello = session.public()
        await websocket.send_json({"type": "hello", "session": hello})
        if session.last_frame:
            await websocket.send_bytes(session.last_frame)
        if session.status in ("connected", "failed", "expired", "cancelled"):
            await websocket.send_json({
                "type": "closed",
                "status": session.status,
                "error": session.error,
                "account": session.account if session.status == "connected" else None,
            })
            return
        send_task = asyncio.create_task(sender())
        recv_task = asyncio.create_task(receiver())
        done, pending = await asyncio.wait(
            {send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in done:
            if not task.cancelled():
                try:
                    task.exception()
                except Exception:  # noqa: BLE001
                    pass
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        session.unsubscribe(queue)
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass


@app.get("/admin/audit", dependencies=[Depends(require_admin_or_key)])
def admin_audit() -> dict[str, Any]:
    lines: list[str] = []
    try:
        if AUDIT_FILE.exists():
            lines = AUDIT_FILE.read_text(encoding="utf-8").splitlines()[-50:]
    except OSError:
        pass
    return {"ok": True, "lines": lines}


def _validate_key_scope(accounts: list[str] | None, models: list[str] | None) -> tuple[list[str], list[str]]:
    accounts = list(accounts or [])
    models = list(models or [])
    valid_accounts = {a["id"] for a in vault.list_accounts()}
    bad_accounts = [a for a in accounts if a not in valid_accounts]
    if bad_accounts:
        raise HTTPException(status_code=400, detail="conta_inexistente: " + ", ".join(bad_accounts))
    bad_models = [m for m in models if m not in ALLOWED_MODELS]
    if bad_models:
        raise HTTPException(status_code=400, detail="modelo_invalido: " + ", ".join(bad_models))
    return accounts, models


@app.get("/admin/keys", dependencies=[Depends(require_admin_or_key)])
def admin_keys() -> dict[str, Any]:
    return {
        "ok": True,
        "keys": KEY_STORE.list(),
        "accounts": vault.list_accounts(),
        "models": list(ALLOWED_MODELS),
    }


@app.post("/admin/keys", dependencies=[Depends(require_admin_or_key)])
def admin_key_create(body: KeyCreate) -> dict[str, Any]:
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="nome_obrigatorio")
    accounts, models = _validate_key_scope(body.allowed_accounts, body.models)
    public, raw = KEY_STORE.create(
        body.name, accounts, models,
        expires_at=body.expires_at,
        rate_limit_per_day=body.rate_limit_per_day,
    )
    _audit("api_key_create", f"{public['name']} ({public['id']})")
    return {"ok": True, "key": public, "raw": raw}


@app.patch("/admin/keys/{key_id}", dependencies=[Depends(require_admin_or_key)])
def admin_key_update(key_id: str, body: KeyUpdate) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if body.name is not None:
        if not body.name.strip():
            raise HTTPException(status_code=400, detail="nome_obrigatorio")
        fields["name"] = body.name.strip()[:80]
    if body.enabled is not None:
        fields["enabled"] = body.enabled
    if body.allowed_accounts is not None or body.models is not None:
        current = KEY_STORE.get(key_id)
        if not current:
            raise HTTPException(status_code=404, detail="key_not_found")
        accounts, models = _validate_key_scope(
            body.allowed_accounts if body.allowed_accounts is not None else current.get("allowed_accounts"),
            body.models if body.models is not None else current.get("models"),
        )
        fields["allowed_accounts"] = accounts
        fields["models"] = models
    if body.expires_at is not None:
        fields["expires_at"] = body.expires_at
    if body.rate_limit_per_day is not None:
        fields["rate_limit_per_day"] = max(0, body.rate_limit_per_day)
    updated = KEY_STORE.update(key_id, **fields)
    if not updated:
        raise HTTPException(status_code=404, detail="key_not_found")
    _audit("api_key_update", f"{updated['name']} ({key_id})")
    return {"ok": True, "key": updated}


@app.post("/admin/keys/{key_id}/rotate", dependencies=[Depends(require_admin_or_key)])
def admin_key_rotate(key_id: str) -> dict[str, Any]:
    result = KEY_STORE.rotate(key_id)
    if not result:
        raise HTTPException(status_code=404, detail="key_not_found")
    public, raw = result
    _audit("api_key_rotate", f"{public['name']} ({key_id})")
    return {"ok": True, "key": public, "raw": raw}


@app.delete("/admin/keys/{key_id}", dependencies=[Depends(require_admin_or_key)])
def admin_key_delete(key_id: str) -> dict[str, Any]:
    if not KEY_STORE.delete(key_id):
        raise HTTPException(status_code=404, detail="key_not_found")
    THREAD_STORE.delete_for_key(key_id)
    _audit("api_key_delete", key_id)
    return {"ok": True}


@app.get("/admin/status", dependencies=[Depends(require_admin_or_key)])
def admin_status() -> dict[str, Any]:
    media = []
    try:
        files = [p for p in MEDIA_DIR.glob("*") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[:60]:
            media.append({
                "name": p.name,
                "bytes": p.stat().st_size,
                "mtime": int(p.stat().st_mtime),
                "url": _media_url(p.name),
            })
    except Exception:  # noqa: BLE001
        pass
    with TASKS_LOCK:
        tasks = sorted(
            TASKS.values(), key=lambda t: t.get("created_at") or 0, reverse=True,
        )[:30]
    return {
        "ok": True,
        "version": VERSION,
        "mode": MODE,
        "accounts": vault.list_accounts(),
        "tasks": tasks,
        "media": media,
        "keys_count": len(KEY_STORE.list()),
        "threads_count": THREAD_STORE.count(),
        "security": {
            "api_key_enabled": bool(API_KEY),
            "admin_password_file": "data/admin_password.txt",
            "session_ttl": SESSION_TTL,
            "bind": "127.0.0.1",
            "tls": False,
        },
    }


DONATE_HTML = BASE_DIR / "donate.html"
DONATE_JS = BASE_DIR / "donate.js"


def _donate_amount(valor: str | None) -> float | None:
    if not valor:
        return None
    try:
        amount = float(str(valor).replace(",", "."))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="valor_invalido")
    if amount <= 0 or amount > 1_000_000:
        raise HTTPException(status_code=400, detail="valor_invalido")
    return round(amount, 2)


@app.get("/donate", response_class=HTMLResponse)
def donate_page():
    try:
        return DONATE_HTML.read_text(encoding="utf-8")
    except OSError:
        return HTMLResponse("<h1>donate.html não encontrado</h1>", status_code=500)


@app.get("/donate/assets/donate.js")
def donate_script():
    return FileResponse(DONATE_JS, media_type="application/javascript")


@app.get("/donate/info")
def donate_info(valor: str | None = None) -> dict[str, Any]:
    amount = _donate_amount(valor)
    return {
        "ok": True,
        "payload": build_pix_payload(amount),
        "amount": amount,
        "name": PIX_NAME,
        "city": PIX_CITY,
        "description": PIX_DESCRIPTION,
    }


@app.get("/donate/qr.svg")
def donate_qr_svg(valor: str | None = None):
    amount = _donate_amount(valor)
    return Response(
        content=qr_svg(build_pix_payload(amount)),
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/donate/qr.png")
def donate_qr_png(valor: str | None = None):
    amount = _donate_amount(valor)
    return Response(
        content=qr_png(build_pix_payload(amount)),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def _keepalive_loop() -> None:
    """Renova sessões perto do vencimento sem abrir navegador."""
    await asyncio.sleep(5)
    while True:
        try:
            now = time.time()
            for account in vault.list_accounts():
                exp = account.get("expires_at") or 0
                last = account.get("last_keepalive_at") or 0
                if exp and exp - now < 36 * 3600 and now - last > 6 * 3600:
                    raw = vault.get_account(account["id"])
                    if raw:
                        try:
                            await asyncio.to_thread(_renew_account, raw, True)
                            vault.mark(account["id"], True, "")
                        except MuseAuthError as exc:
                            vault.mark(account["id"], False, str(exc)[:300])
                        except Exception:  # noqa: BLE001
                            pass
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(max(60, KEEPALIVE_INTERVAL))


@app.on_event("startup")
async def _startup() -> None:
    if not os.environ.get("MUSE_ROUTER_ADMIN_PASSWORD"):
        print(f"[muse-router] senha do painel em {ADMIN_PASSWORD_FILE}", flush=True)
    if not API_KEY:
        print("[muse-router] API key desativada (painel > Segurança para gerar)", flush=True)
    asyncio.create_task(_keepalive_loop())


@app.on_event("shutdown")
async def _shutdown() -> None:
    try:
        await LOGIN_MANAGER.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        client.close()
    except Exception:  # noqa: BLE001
        pass
