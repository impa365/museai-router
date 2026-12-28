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

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from api_keys import ALLOWED_MODELS, ApiKeyStore
from muse_client import (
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
import tool_bridge
from threads import ThreadStore
from vault import CookieVault

VERSION = "0.6.2"
MODE = os.environ.get("MUSE_ROUTER_MODE", "mock").strip().lower()
KEEPALIVE_INTERVAL = int(os.environ.get("MUSE_ROUTER_KEEPALIVE_SECONDS", "900"))
# O muse.ai entrega no máximo 60s por geração; acima disso ele pergunta se pode
# continuar, e a automação não responde essa pergunta (a tarefa ficaria presa).
MAX_VIDEO_SECONDS = int(os.environ.get("MUSE_ROUTER_MAX_VIDEO_SECONDS", "60"))
# Tarefas assíncronas esperam a conta ficar livre em vez de morrer com 409.
MEDIA_QUEUE_WAIT = float(os.environ.get("MUSE_ROUTER_MEDIA_QUEUE_SECONDS", "3600"))

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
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
    # Protocolo de ferramentas (OpenAI): chamadas feitas pelo assistente e
    # resultados devolvidos pelo agente em role="tool".
    name: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


class ChatRequest(BaseModel):
    model: str = "muse-spark"
    messages: list[ChatMessage] = Field(default_factory=list)
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    user: str | None = None
    account_id: str | None = None
    session_id: str | None = None
    conversation_id: str | None = None
    thread_id: str | None = None
    metadata: dict[str, Any] | None = None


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


class ImageRequest(BaseModel):
    prompt: str = ""
    model: str = "muse-image"
    n: int = 1
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"
    images: list[Any] | None = None
    reference_image: str | None = None
    image: str | None = None
    timeout: int | None = None
    account_id: str | None = None


class VideoRequest(BaseModel):
    prompt: str = ""
    model: str = "muse-video"
    duration: int = 6
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    images: list[Any] | None = None
    reference_image: str | None = None
    image: str | None = None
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


def _tool_names_by_id(messages: list[ChatMessage]) -> dict[str, str]:
    """tool_call_id -> nome da ferramenta, a partir das chamadas do assistente."""
    names: dict[str, str] = {}
    for m in messages:
        for call in m.tool_calls or []:
            if isinstance(call, dict) and call.get("id"):
                names[str(call["id"])] = tool_bridge.call_name(call)
    return names


def _tool_result_text(m: ChatMessage, names: dict[str, str]) -> str:
    call_id = (m.tool_call_id or "").strip() or None
    name = (m.name or "").strip() or (names.get(call_id or "") or None)
    return tool_bridge.render_tool_result(name, call_id, _content_text(m.content))


def prompt_from(messages: list[ChatMessage],
                tools: tool_bridge.ToolContext | None = None) -> str:
    """Junta o histórico em um prompt (o router é stateless e pode trocar de conta).

    Com ferramentas ativas, acrescenta o catálogo e reescreve as chamadas
    anteriores do assistente e os resultados (role="tool") via tool_bridge.
    """
    system: list[str] = []
    turns: list[tuple[str, str]] = []
    names = _tool_names_by_id(messages)
    for m in messages:
        role = (m.role or "").strip().lower()
        if role in ("tool", "function"):
            turns.append(("tool", _tool_result_text(m, names)))
            continue
        text = _content_text(m.content).strip()
        if role == "assistant" and m.tool_calls:
            calls = tool_bridge.render_assistant_calls(m.tool_calls)
            text = "\n".join(x for x in (text, calls) if x)
        if not text:
            continue
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))
    instructions = tool_bridge.build_instructions(tools) if tools else ""
    if len(turns) == 1 and not system and not instructions and turns[0][0] == "user":
        return turns[0][1]
    parts: list[str] = []
    if system:
        parts.append("Contexto e instruções:\n" + "\n\n".join(system))
    if instructions:
        parts.append(instructions)
    for role, text in turns:
        if role == "tool":
            parts.append(text)
            continue
        label = "Assistente" if role == "assistant" else "Usuário"
        parts.append(f"{label}:\n{text}")
    if instructions:
        parts.append(tool_bridge.reminder(tools))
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


def _inbound_turns(messages: list[ChatMessage]) -> list[str]:
    """Tudo que o cliente acrescenta à conversa: falas do usuário e resultados
    de ferramentas. É o que precisa chegar ao Muse em uma thread já aberta."""
    names = _tool_names_by_id(messages)
    turns: list[str] = []
    for m in messages:
        role = (m.role or "").strip().lower()
        if role in ("tool", "function"):
            turns.append(_tool_result_text(m, names))
        elif role == "user":
            text = _content_text(m.content).strip()
            if text:
                turns.append(text)
    return turns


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
    tools: tool_bridge.ToolContext | None = None,
) -> tuple[str, list[str], str, bool]:
    """Decide se envia o histórico completo (thread nova) ou só o novo turno.

    Os turnos contados são os do cliente (usuário + resultados de ferramentas),
    para que um role="tool" novo seja enviado em vez de repetir o último pedido.
    """
    full_prompt = prompt_from(messages, tools)
    turns = _inbound_turns(messages)
    user_turns = _user_turns(messages)
    first_hash = _hash_text(user_turns[0]) if user_turns else _hash_text(full_prompt)
    if not record or not record.get("thread_url"):
        return full_prompt, turns, first_hash, False

    def incremental() -> str:
        if len(turns) > count:
            text = "\n\n".join(turns[count:])
        elif turns:
            text = turns[-1]
        else:
            return full_prompt
        note = tool_bridge.reminder(tools) if tools else ""
        return text + "\n\n" + note if note else text

    count = int(record.get("user_count") or 0)
    same_first = first_hash == (record.get("first_user_hash") or "")
    if session.get("explicit"):
        return incremental(), turns, first_hash, True
    if same_first and len(turns) >= count:
        return incremental(), turns, first_hash, True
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
    # Também divide textos curtos, sem remover espaços nem normalizar Unicode.
    size = min(size, max(1, (len(text) + 1) // 2))
    for i in range(0, len(text), size):
        yield text[i:i + size]


def _sse(obj: dict[str, Any]) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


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
        "cookies_changed": bool(res.get("changed")),
        "account": vault.public(vault.get_account(account_id) or account),
    }


@app.post("/accounts/renew", dependencies=[Depends(require_admin_or_key)])
def renew_all_accounts() -> dict[str, Any]:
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
            },
            {
                "id": "muse-image",
                "object": "model",
                "created": 0,
                "owned_by": "muse",
            },
            {
                "id": "muse-video",
                "object": "model",
                "created": 0,
                "owned_by": "muse",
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
    session = _session_from(request, req, req.messages)
    record = _thread_for(key_id, session, allowed)
    tools = tool_bridge.ToolContext.from_request(
        req.tools, req.tool_choice, req.parallel_tool_calls,
    )
    prompt, turns, first_hash, same_thread = _prompt_for_thread(
        req.messages, record, session, tools,
    )
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="empty_prompt")
    record_account = record["account_id"] if record and same_thread else None
    thread_url = record["thread_url"] if record and same_thread else None
    pin_allowed = {record_account} if record_account else allowed
    next_count, next_first = _next_thread_state(record, session, turns, first_hash, same_thread)
    model = "muse-spark"
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    if req.stream:
        try:
            account = _acquire_working(
                record_account or req.account_id, allowed=pin_allowed,
            )
        except MuseAuthError as e:
            raise HTTPException(status_code=401, detail=str(e))

        def generate():
            finish = "stop"
            buffered_len = result_len = content_len = tool_call_count = 0
            try:
                yield _sse({
                    "id": cid, "object": "chat.completion.chunk", "created": created,
                    "model": req.model or model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                })
                if tools.active:
                    # Com ferramentas, o texto é segurado: o envelope intermediário
                    # não pode vazar e vira delta.tool_calls só no final.
                    buffered: list[str] = []
                    last_ping = time.time()
                    for delta in client.stream(account, prompt, thread_url=thread_url):
                        buffered.append(delta)
                        buffered_len += len(delta)
                        if time.time() - last_ping >= 5:
                            last_ping = time.time()
                            yield ": keep-alive\n\n"
                    result = getattr(client, "last_result", None) or {}
                    result_text = str(result.get("text") or "")
                    result_len = len(result_text)
                    parsed = tool_bridge.parse_response(
                        result_text or "".join(buffered), tools,
                    )
                    finish = parsed.finish_reason
                    content_len = len(parsed.content or "")
                    tool_call_count = len(parsed.tool_calls)
                    for delta in tool_bridge.stream_deltas(parsed):
                        # Só o texto é fatiado; chamadas mantêm index/id/arguments.
                        parts = (
                            ({"content": part} for part in _chunks(delta["content"]))
                            if "content" in delta else (delta,)
                        )
                        for part in parts:
                            yield _sse({
                                "id": cid, "object": "chat.completion.chunk", "created": created,
                                "model": req.model or model,
                                "choices": [{"index": 0, "delta": part, "finish_reason": None}],
                            })
                else:
                    for delta in client.stream(account, prompt, thread_url=thread_url):
                        buffered_len += len(delta)
                        content_len += len(delta)
                        for part in _chunks(delta):
                            yield _sse({
                                "id": cid, "object": "chat.completion.chunk", "created": created,
                                "model": req.model or model,
                                "choices": [{"index": 0, "delta": {"content": part}, "finish_reason": None}],
                            })
                result = getattr(client, "last_result", None) or {}
                result_len = len(str(result.get("text") or ""))
                _record_thread(
                    key_id, session, account["id"], result, turns, next_first,
                    user_count=next_count,
                )
                _persist_result_cookies(account["id"], result)
                vault.mark(account["id"], True, "")
                vault.touch(account)
                print(
                    f"[muse-stream] finish_reason={finish} buffered_len={buffered_len} "
                    f"result_len={result_len} content_len={content_len} "
                    f"tool_calls={tool_call_count} error=none", flush=True,
                )
                yield _sse({
                    "id": cid, "object": "chat.completion.chunk", "created": created,
                    "model": req.model or model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                })
                yield "data: [DONE]\n\n"
            except Exception as e:  # noqa: BLE001
                # Só o tipo do erro: não registrar prompts, resultados, cookies ou chaves.
                print(
                    f"[muse-stream] finish_reason=error buffered_len={buffered_len} "
                    f"result_len={result_len} content_len={content_len} "
                    f"tool_calls={tool_call_count} error={type(e).__name__}", flush=True,
                )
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
        result, account = _run_session(
            lambda a: client.complete(a, prompt, thread_url=thread_url),
            account_id=record_account,
            allowed=pin_allowed,
        )
    except MuseAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="muse_client_error: " + str(e))

    _record_thread(
        key_id, session, account["id"], result, turns, next_first,
        user_count=next_count,
    )
    response.headers.update(_session_headers(session, account["id"], result.get("thread_url")))
    text = result.get("text", "")
    parsed = tool_bridge.parse_response(text, tools)
    usage = result.get("usage") or {
        "prompt_tokens": max(1, len(prompt.split())),
        "completion_tokens": max(1, len(text.split())),
        "total_tokens": max(2, len(prompt.split()) + len(text.split())),
    }
    return {
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": req.model or model,
        "choices": [
            {
                "index": 0,
                "message": tool_bridge.message_payload(parsed),
                "finish_reason": parsed.finish_reason,
            }
        ],
        "usage": usage,
    }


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
            if item.get("role"):
                messages.append(ChatMessage(role=item["role"], content=item.get("content")))
            elif item.get("type") == "input_text":
                messages.append(ChatMessage(role="user", content=item.get("text")))
            elif item.get("type") == "function_call_output":
                messages.append(ChatMessage(
                    role="user",
                    content="Resultado da ferramenta:\n" + str(item.get("output") or ""),
                ))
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
        role = str(m.get("role") or "user")
        content = m.get("content")
        if isinstance(content, list):
            parts = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") in (None, "text"):
                    parts.append(str(block.get("text") or ""))
                elif block.get("type") == "tool_result":
                    parts.append("Resultado da ferramenta:\n" + str(block.get("content") or ""))
            content = "\n".join(parts)
        messages.append(ChatMessage(role=role, content=content))
    return messages


def _anthropic_prompt(req: AnthropicRequest) -> str:
    return prompt_from(_anthropic_messages(req))


def _responses_object(cid: str, model: str, text: str, usage: dict[str, int]) -> dict[str, Any]:
    return {
        "id": cid,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": [{
            "type": "message",
            "id": "msg_" + cid.split("_", 1)[-1],
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }],
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
            "total_tokens": usage["total_tokens"],
        },
    }


@app.post("/v1/responses", dependencies=[Depends(require_key)])
def responses_api(req: ResponsesRequest, request: Request, response: Response):
    messages = _responses_messages(req)
    if not messages:
        raise HTTPException(status_code=400, detail="input_empty")
    scope = _scope(request)
    _check_model(scope, "muse-spark")
    allowed = _allowed_accounts(scope)
    key_id = _key_id(scope)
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
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="input_empty")
    record_account = record["account_id"] if record and same_thread else None
    thread_url = record["thread_url"] if record and same_thread else None
    pin_allowed = {record_account} if record_account else allowed
    next_count, next_first = _next_thread_state(record, session, turns, first_hash, same_thread)
    model = "muse-spark"
    cid = "resp_" + uuid.uuid4().hex[:24]

    if req.stream:
        try:
            account = _acquire_working(
                record_account or req.account_id, allowed=pin_allowed,
            )
        except MuseAuthError as e:
            raise HTTPException(status_code=401, detail=str(e))

        def generate():
            item_id = "msg_" + cid.split("_", 1)[-1]
            text = ""
            try:
                yield "event: response.created\ndata: " + json.dumps(
                    {"type": "response.created", "response": {
                        "id": cid, "object": "response", "status": "in_progress",
                        "model": model, "output": []}}, ensure_ascii=False) + "\n\n"
                yield "event: response.output_item.added\ndata: " + json.dumps(
                    {"type": "response.output_item.added", "output_index": 0, "item": {
                        "type": "message", "id": item_id, "status": "in_progress",
                        "role": "assistant", "content": []}}, ensure_ascii=False) + "\n\n"
                yield "event: response.content_part.added\ndata: " + json.dumps(
                    {"type": "response.content_part.added", "item_id": item_id,
                     "output_index": 0, "content_index": 0,
                     "part": {"type": "output_text", "text": "", "annotations": []}},
                    ensure_ascii=False) + "\n\n"
                for delta in client.stream(account, prompt, thread_url=thread_url):
                    text += delta
                    yield "event: response.output_text.delta\ndata: " + json.dumps(
                        {"type": "response.output_text.delta", "item_id": item_id,
                         "output_index": 0, "content_index": 0, "delta": delta},
                        ensure_ascii=False) + "\n\n"
                result = getattr(client, "last_result", None) or {}
                _record_thread(
                    key_id, session, account["id"], result, turns, next_first,
                    user_count=next_count,
                )
                THREAD_STORE.remember_response(cid, key_id, session["id"])
                _persist_result_cookies(account["id"], result)
                vault.mark(account["id"], True, "")
                vault.touch(account)
                yield "event: response.output_text.done\ndata: " + json.dumps(
                    {"type": "response.output_text.done", "item_id": item_id,
                     "output_index": 0, "content_index": 0, "text": text},
                    ensure_ascii=False) + "\n\n"
                usage = result.get("usage") or {}
                final = _responses_object(cid, model, text, {
                    "prompt_tokens": usage.get("prompt_tokens", 0),
                    "completion_tokens": usage.get("completion_tokens", 0),
                    "total_tokens": usage.get("total_tokens", 0),
                })
                yield "event: response.completed\ndata: " + json.dumps(
                    {"type": "response.completed", "response": final},
                    ensure_ascii=False) + "\n\n"
            except Exception as e:  # noqa: BLE001
                vault.mark(account["id"], False, str(e)[:200])
                yield "event: error\ndata: " + json.dumps(
                    {"type": "error", "message": str(e)}) + "\n\n"
            finally:
                POOL.release(account["id"])

        headers = {
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **_session_headers(session, account["id"], thread_url),
        }
        return StreamingResponse(generate(), media_type="text/event-stream", headers=headers)

    try:
        result, account = _run_session(
            lambda a: client.complete(a, prompt, thread_url=thread_url),
            account_id=record_account,
            allowed=pin_allowed,
        )
    except MuseAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="muse_client_error: " + str(e))
    _record_thread(
        key_id, session, account["id"], result, turns, next_first,
        user_count=next_count,
    )
    THREAD_STORE.remember_response(cid, key_id, session["id"])
    response.headers.update(_session_headers(session, account["id"], result.get("thread_url")))
    text = result.get("text", "")
    usage = result.get("usage") or {}
    return _responses_object(cid, model, text, {
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "total_tokens": usage.get("total_tokens", 0),
    })


@app.post("/v1/messages", dependencies=[Depends(require_anthropic_key)])
def anthropic_messages(req: AnthropicRequest, request: Request, response: Response):
    messages = _anthropic_messages(req)
    if not messages:
        raise HTTPException(status_code=400, detail="messages_empty")
    scope = _scope(request)
    _check_model(scope, "muse-spark")
    allowed = _allowed_accounts(scope)
    key_id = _key_id(scope)
    session = _session_from(request, req, messages)
    record = _thread_for(key_id, session, allowed)
    prompt, turns, first_hash, same_thread = _prompt_for_thread(messages, record, session)
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="messages_empty")
    record_account = record["account_id"] if record and same_thread else None
    thread_url = record["thread_url"] if record and same_thread else None
    pin_allowed = {record_account} if record_account else allowed
    next_count, next_first = _next_thread_state(record, session, turns, first_hash, same_thread)
    model = "muse-spark"
    cid = "msg_" + uuid.uuid4().hex[:24]

    if req.stream:
        try:
            account = _acquire_working(
                record_account or req.account_id, allowed=pin_allowed,
            )
        except MuseAuthError as e:
            raise HTTPException(status_code=401, detail=str(e))

        def generate():
            text = ""
            try:
                yield "event: message_start\ndata: " + json.dumps({
                    "type": "message_start",
                    "message": {"id": cid, "type": "message", "role": "assistant",
                                "model": model, "content": [], "stop_reason": None,
                                "stop_sequence": None,
                                "usage": {"input_tokens": 0, "output_tokens": 0}},
                }, ensure_ascii=False) + "\n\n"
                yield "event: content_block_start\ndata: " + json.dumps({
                    "type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }, ensure_ascii=False) + "\n\n"
                for delta in client.stream(account, prompt, thread_url=thread_url):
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
                usage = result.get("usage") or {}
                yield "event: message_delta\ndata: " + json.dumps({
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": usage.get("completion_tokens", 0)},
                }, ensure_ascii=False) + "\n\n"
                yield "event: message_stop\ndata: " + json.dumps(
                    {"type": "message_stop"}, ensure_ascii=False) + "\n\n"
            except Exception as e:  # noqa: BLE001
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
        result, account = _run_session(
            lambda a: client.complete(a, prompt, thread_url=thread_url),
            account_id=record_account,
            allowed=pin_allowed,
        )
    except MuseAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="muse_client_error: " + str(e))
    _record_thread(
        key_id, session, account["id"], result, turns, next_first,
        user_count=next_count,
    )
    response.headers.update(_session_headers(session, account["id"], result.get("thread_url")))
    text = result.get("text", "")
    usage = result.get("usage") or {}
    return {
        "id": cid,
        "type": "message",
        "role": "assistant",
        "model": req.model or model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
        },
    }


PUBLIC_BASE = os.environ.get("MUSE_ROUTER_PUBLIC_BASE", "http://127.0.0.1:8787").rstrip("/")
TASKS_FILE = Path(__file__).resolve().parent / "data" / "tasks.json"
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


def _reference_list(req) -> list[Any]:
    refs: list[Any] = []
    if req.images is not None:
        if not isinstance(req.images, list):
            raise HTTPException(status_code=400, detail="images deve ser um array")
        refs.extend(req.images)
    for legacy in (req.reference_image, req.image):
        if legacy:
            if refs:
                raise HTTPException(status_code=400, detail="use images OU reference_image, não ambos")
            refs.append(legacy)
    if len(refs) > MAX_REFS:
        raise HTTPException(status_code=400, detail=f"no máximo {MAX_REFS} referências")
    return refs


def _aspect_sentence(value: str | None) -> str:
    v = (value or "").strip().lower()
    if any(k in v for k in ("9:16", "9/16", "portrait", "vertical", "retrato", "720x1280", "1080x1920")):
        return "Proporção 9:16 vertical (retrato), preenchendo a tela, sem barras pretas."
    if any(k in v for k in ("16:9", "16/9", "landscape", "horizontal", "paisagem", "1280x720", "1920x1080")):
        return "Proporção 16:9 horizontal (paisagem)."
    if any(k in v for k in ("1:1", "square", "quadrada", "1024x1024")):
        return "Proporção 1:1 quadrada."
    if any(k in v for k in ("4:3", "4/3")):
        return "Proporção 4:3."
    if any(k in v for k in ("3:4", "3/4")):
        return "Proporção 3:4 vertical."
    if value:
        return f"Proporção {value}."
    return ""


def _build_image_prompt(req: ImageRequest, has_refs: bool) -> str:
    parts = []
    if has_refs:
        parts.append(
            "Use somente as imagens de referência anexadas nesta mensagem para criar ou editar a imagem."
        )
    else:
        parts.append(
            "Crie uma imagem totalmente nova a partir da descrição abaixo. "
            "Não use imagens do histórico nem peça arquivos ao usuário."
        )
    parts.append(req.prompt.strip())
    aspect = _aspect_sentence(req.aspect_ratio or req.size)
    if aspect:
        parts.append(aspect)
    return "\n".join(p for p in parts if p)


def _build_video_prompt(req: VideoRequest, has_refs: bool) -> str:
    parts = [f"Gere um vídeo de {req.duration or 6} segundos."]
    if has_refs:
        parts.append(
            "Use somente a(s) imagem(ns) de referência anexada(s) nesta mensagem; "
            "se houver mais de uma, a primeira é o quadro inicial."
        )
    else:
        parts.append(
            "Crie um vídeo totalmente novo a partir da descrição abaixo. "
            "Não use imagens do histórico nem peça arquivos ao usuário."
        )
    parts.append(req.prompt.strip())
    aspect = _aspect_sentence(req.aspect_ratio or req.size)
    if aspect:
        parts.append(aspect)
    if req.resolution:
        parts.append(f"Qualidade: {req.resolution}.")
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
    prompt = _build_image_prompt(req, bool(refs))
    timeout = int(req.timeout or 240)
    data = []
    for _ in range(max(1, min(req.n, 4))):
        res = _run_media(prompt, "image", timeout, refs, req.account_id, allowed=allowed)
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
    prompt = _build_image_prompt(req, bool(refs))
    task = _create_image_task(req, prompt, refs, allowed=allowed, key_id=key_id)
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
    res = await asyncio.to_thread(
        _run_media, _build_image_prompt(req, True), "image",
        int(timeout or 240), refs, account_id, allowed,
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
    duration = int(req.duration or 6)
    if duration < 1:
        duration = 6
    if duration > MAX_VIDEO_SECONDS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"muse_video_max_duration: o muse.ai gera até {MAX_VIDEO_SECONDS}s "
                "por vídeo; reduza a duração ou divida em partes"
            ),
        )
    return duration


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
    req.duration = _video_duration(req)
    prompt = _build_video_prompt(req, bool(refs))
    task = _create_video_task(
        prompt, refs, int(req.timeout or 600), req.account_id,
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
def _shutdown() -> None:
    try:
        client.close()
    except Exception:  # noqa: BLE001
        pass
