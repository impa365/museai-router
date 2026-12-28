# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Navegador remoto efêmero para conectar contas do muse.ai pelo painel.

Cria um Chromium isolado apenas durante o login, transmite a tela por CDP
screencast (JPEG via WebSocket) e encaminha mouse/teclado. Quando o login é
detectado e validado em /api/session, os cookies vão para o cofre criptografado
e o navegador é encerrado — o uso normal continua no Chromium headless do
PlaywrightClient.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import secrets
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from muse_client import MuseAuthError, UA_DEFAULT, renew_session

LOGIN_WIDTH = int(os.environ.get("MUSE_ROUTER_LOGIN_WIDTH", "1280"))
LOGIN_HEIGHT = int(os.environ.get("MUSE_ROUTER_LOGIN_HEIGHT", "800"))
LOGIN_TTL = float(os.environ.get("MUSE_ROUTER_LOGIN_TTL_SECONDS", "300"))
START_URL = os.environ.get("MUSE_ROUTER_LOGIN_URL", "https://muse.ai/")
ALLOW_INSECURE = os.environ.get("MUSE_ROUTER_LOGIN_ALLOW_HTTP", "0") == "1"
ALLOWED_DOMAINS = (
    "muse.ai",
    "facebook.com",
    "fbcdn.net",
    "facebook.net",
    "meta.com",
    "instagram.com",
    "cdninstagram.com",
    "whatsapp.com",
    "whatsapp.net",
    "threads.net",
    "threads.com",
    "messenger.com",
    "google.com",
    "googleusercontent.com",
    "gstatic.com",
    "recaptcha.net",
    "hcaptcha.com",
    "cloudflare.com",
    "apple.com",
)
_EXTRA = tuple(
    item.strip().lower().lstrip(".")
    for item in os.environ.get("MUSE_ROUTER_LOGIN_EXTRA_DOMAINS", "").split(",")
    if item.strip()
)
if _EXTRA:
    ALLOWED_DOMAINS = ALLOWED_DOMAINS + _EXTRA
MAX_SUBSCRIBER_QUEUE = 128
MAX_INPUT_TEXT = 4000
MAX_WS_TEXT = 65536
MAX_FRAME_BYTES = 2 * 1024 * 1024


def _allowed_url(url: str) -> bool:
    try:
        parts = urlparse(url or "")
    except Exception:  # noqa: BLE001
        return False
    if parts.scheme in ("data", "blob", "about"):
        return True
    if parts.scheme != "https":
        if not (ALLOW_INSECURE and parts.scheme == "http"):
            return False
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in ALLOWED_DOMAINS)


def _cookie_payload(raw_cookies: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for cookie in raw_cookies or []:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "").strip()
        value = cookie.get("value")
        if not name or not value:
            continue
        domain = str(cookie.get("domain") or ".muse.ai").strip().lower()
        host = domain.lstrip(".")
        if not (host == "muse.ai" or host.endswith(".muse.ai")):
            continue
        exp = cookie.get("expires")
        try:
            exp_value = float(exp) if exp and float(exp) > 0 else None
        except (TypeError, ValueError):
            exp_value = None
        same = cookie.get("sameSite")
        if isinstance(same, str) and same.strip():
            same = same.strip().lower()
        else:
            same = "lax"
        out.append({
            "name": name,
            "value": str(value),
            "domain": cookie.get("domain") or ".muse.ai",
            "path": cookie.get("path") or "/",
            "expirationDate": exp_value,
            "httpOnly": bool(cookie.get("httpOnly")),
            "secure": bool(cookie.get("secure")),
            "sameSite": same,
        })
    return out


def _merge_cookie_values(
    raw: list[dict[str, Any]],
    values: dict[str, str] | None,
    expires: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    merged = [dict(item) for item in raw]
    by_name = {item.get("name"): item for item in merged}
    exp_map = expires or {}
    for name, value in (values or {}).items():
        if not name or not value:
            continue
        exp = exp_map.get(name)
        try:
            exp_value = int(float(exp)) if exp else None
        except (TypeError, ValueError):
            exp_value = None
        if name in by_name:
            item = by_name[name]
            item["value"] = str(value)
            if exp_value:
                item["expirationDate"] = exp_value
        else:
            item = {
                "name": name,
                "value": str(value),
                "domain": "muse.ai" if name.startswith("__Host-") else ".muse.ai",
                "path": "/",
                "expirationDate": exp_value,
                "httpOnly": name.startswith(("hatch_", "__Host-")),
                "secure": True,
                "sameSite": "lax",
            }
            merged.append(item)
            by_name[name] = item
    return merged


def _cookie_header(cookies: list[dict[str, Any]]) -> str:
    return "; ".join(
        f"{item.get('name')}={item.get('value')}"
        for item in cookies
        if item.get("name") and item.get("value")
    )


def _clamp(value: Any, low: float, high: float, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if number < low:
        return low
    if number > high:
        return high
    return number


class LoginSession:
    def __init__(self, label: str = "") -> None:
        self.id = "login_" + secrets.token_hex(16)
        self.ticket = secrets.token_urlsafe(32)
        self.label = (label or "").strip()[:120]
        self.status = "starting"  # starting|waiting|connected|failed|expired|cancelled
        self.created_at = time.time()
        self.expires_at = self.created_at + LOGIN_TTL
        self.last_activity = self.created_at
        self.finished_at: float | None = None
        self.context: Any = None
        self.page: Any = None
        self.cdp: Any = None
        self._pw: Any = None
        self._browser: Any = None
        self.subscribers: set[asyncio.Queue] = set()
        self.last_frame: bytes | None = None
        self.last_frame_at = 0.0
        self.cdp_has_frame = False
        self._wired_pages: set[int] = set()
        self.frame_w = LOGIN_WIDTH
        self.frame_h = LOGIN_HEIGHT
        self.url = ""
        self.title = ""
        self.error = ""
        self.validation_error = ""
        self.account: dict[str, Any] | None = None
        self.ready = asyncio.Event()
        self.closed_resources = False
        self._screenshot_task: asyncio.Task | None = None
        self._complete_lock = asyncio.Lock()
        self._last_validation_sig = ""
        self._last_validation_at = 0.0

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "status": self.status,
            "created_at": int(self.created_at),
            "expires_at": int(self.expires_at),
            "url": self.url,
            "title": self.title,
            "width": self.frame_w,
            "height": self.frame_h,
            "error": self.error,
            "validation_error": self.validation_error,
            "account": self.account if self.status == "connected" else None,
        }

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=MAX_SUBSCRIBER_QUEUE)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.subscribers.discard(queue)

    def broadcast(self, kind: str, payload: Any) -> None:
        for queue in list(self.subscribers):
            try:
                queue.put_nowait((kind, payload))
            except asyncio.QueueFull:
                if kind != "frame":
                    continue
                # Para quadros, descarta o quadro mais antigo se possível e tenta de novo.
                try:
                    old_kind, old_payload = queue.get_nowait()
                    if old_kind != "frame":
                        try:
                            queue.put_nowait((old_kind, old_payload))
                        except asyncio.QueueFull:
                            pass
                    queue.put_nowait((kind, payload))
                except Exception:  # noqa: BLE001
                    pass

    def event(self, event_type: str, **payload: Any) -> None:
        self.broadcast("json", {"type": event_type, **payload})

    def push_frame(self, data: bytes) -> None:
        if not data or len(data) > MAX_FRAME_BYTES:
            return
        self.last_frame = data
        self.last_frame_at = time.time()
        self.broadcast("frame", data)


class RemoteLoginManager:
    def __init__(
        self,
        vault: Any,
        audit: Callable[[str, str], None] | None = None,
        launcher: Callable[[], Awaitable[tuple[Any, Any]]] | None = None,
    ) -> None:
        self.vault = vault
        self.audit = audit or (lambda _action, _detail="": None)
        self._launcher = launcher
        self._sessions: dict[str, LoginSession] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def get(self, session_id: str) -> LoginSession | None:
        return self._sessions.get(session_id)

    def list_public(self) -> list[dict[str, Any]]:
        now = time.time()
        return [
            session.public()
            for session in self._sessions.values()
            if session.finished_at is None or now - session.finished_at < 20
        ]

    async def _launch(self) -> tuple[Any, Any]:
        if self._launcher is not None:
            return await self._launcher()
        from playwright.async_api import async_playwright

        pw = await async_playwright().start()
        try:
            browser = await pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--disable-background-networking",
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--mute-audio",
                ],
            )
        except Exception:
            try:
                await pw.stop()
            except Exception:  # noqa: BLE001
                pass
            raise
        return pw, browser

    async def start(self, label: str = "") -> LoginSession:
        for existing in list(self._sessions.values()):
            if existing.status in ("starting", "waiting"):
                await self.cancel(existing.id)
        session = LoginSession(label)
        self._sessions[session.id] = session
        task = asyncio.create_task(self._session_main(session), name=f"muse-login-{session.id}")
        self._tasks[session.id] = task
        try:
            await asyncio.wait_for(session.ready.wait(), timeout=50.0)
        except asyncio.TimeoutError:
            session.status = "failed"
            session.error = "tempo esgotado ao abrir o navegador de login"
            session.finished_at = time.time()
            task.cancel()
        if session.status == "failed":
            error = session.error or "falha ao abrir o navegador de login"
            self._sessions.pop(session.id, None)
            self._tasks.pop(session.id, None)
            raise RuntimeError(error)
        return session

    async def cancel(self, session_id: str) -> bool:
        session = self._sessions.get(session_id)
        if not session:
            return False
        if session.status in ("starting", "waiting"):
            session.status = "cancelled"
            session.error = "cancelado pelo usuário"
            session.finished_at = time.time()
            session.event("cancelled", message=session.error)
            self.audit("login_browser_cancel", session.label[:80])
            task = self._tasks.get(session_id)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            else:
                await self._cleanup(session)
        return True

    async def stop(self) -> None:
        for session_id in list(self._sessions):
            session = self._sessions.get(session_id)
            if not session:
                continue
            task = self._tasks.get(session_id)
            if task and not task.done():
                task.cancel()
        for task in list(self._tasks.values()):
            if not task.done():
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        for session in list(self._sessions.values()):
            await self._cleanup(session)
        self._sessions.clear()
        self._tasks.clear()

    async def _forget_later(self, session_id: str, delay: float = 30.0) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._sessions.pop(session_id, None)
        self._tasks.pop(session_id, None)

    async def _route_handler(self, route: Any) -> None:
        try:
            url = route.request.url
        except Exception:  # noqa: BLE001
            url = ""
        try:
            if _allowed_url(url):
                await route.continue_()
            else:
                await route.abort()
        except Exception:  # noqa: BLE001
            pass

    async def _on_screencast_frame(
        self,
        session: LoginSession,
        params: dict[str, Any],
        cdp: Any = None,
    ) -> None:
        sender = cdp or session.cdp
        try:
            current = cdp is None or session.cdp is cdp
            if session.status in ("starting", "waiting") and current:
                raw = params.get("data") or ""
                if raw:
                    data = base64.b64decode(raw)
                    meta = params.get("metadata") or {}
                    try:
                        width = int(meta.get("deviceWidth") or 0)
                        height = int(meta.get("deviceHeight") or 0)
                    except (TypeError, ValueError):
                        width = height = 0
                    if width > 0:
                        session.frame_w = width
                    if height > 0:
                        session.frame_h = height
                    session.cdp_has_frame = True
                    session.push_frame(data)
        except Exception:  # noqa: BLE001
            pass
        finally:
            session_id = params.get("sessionId")
            if session_id is not None and sender is not None:
                try:
                    await sender.send("Page.screencastFrameAck", {"sessionId": session_id})
                except Exception:  # noqa: BLE001
                    pass

    async def _start_screencast(self, session: LoginSession, page: Any) -> None:
        """Anexa o screencast à página ativa (inclusive pop-ups de OAuth)."""
        if session.closed_resources or session.context is None or page is None:
            return
        try:
            if page.is_closed():
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            cdp = await session.context.new_cdp_session(page)
        except Exception:  # noqa: BLE001
            return
        old = session.cdp
        session.cdp = cdp
        session.page = page
        session.cdp_has_frame = False
        if old is not None and old is not cdp:
            try:
                await old.detach()
            except Exception:  # noqa: BLE001
                pass
        if id(page) not in session._wired_pages:
            session._wired_pages.add(id(page))
            try:
                page.on("close", lambda *_args, p=page: asyncio.create_task(
                    self._on_page_close(session, p)
                ))
            except Exception:  # noqa: BLE001
                pass
        try:
            await cdp.send("Page.enable")
            cdp.on("Page.screencastFrame", lambda params, c=cdp: asyncio.create_task(
                self._on_screencast_frame(session, params, c)
            ))
            await cdp.send("Page.startScreencast", {
                "format": "jpeg",
                "quality": 60,
                "maxWidth": LOGIN_WIDTH,
                "maxHeight": LOGIN_HEIGHT,
                "everyNthFrame": 1,
            })
        except Exception:  # noqa: BLE001
            try:
                await cdp.detach()
            except Exception:  # noqa: BLE001
                pass
            if session.cdp is cdp:
                session.cdp = None

    async def _on_new_page(self, session: LoginSession, page: Any) -> None:
        if session.closed_resources or session.status not in ("starting", "waiting"):
            return
        await self._start_screencast(session, page)

    async def _on_page_close(self, session: LoginSession, page: Any) -> None:
        if session.closed_resources or session.status not in ("starting", "waiting"):
            return
        if session.page is not page or session.context is None:
            return
        for other in reversed(list(session.context.pages or [])):
            if other is page:
                continue
            try:
                if not other.is_closed():
                    await self._start_screencast(session, other)
                    return
            except Exception:  # noqa: BLE001
                continue

    async def _screenshot_loop(self, session: LoginSession) -> None:
        """Rede de segurança: se o CDP não entregar quadros, captura JPEG."""
        try:
            while session.status in ("starting", "waiting"):
                page = session.page
                if page is None:
                    break
                if not session.cdp_has_frame:
                    try:
                        data = await page.screenshot(type="jpeg", quality=60, full_page=False)
                        session.push_frame(data)
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(0.8)
        except asyncio.CancelledError:
            return

    async def _session_main(self, session: LoginSession) -> None:
        try:
            pw, browser = await self._launch()
            session._pw = pw
            session._browser = browser
            context = await browser.new_context(
                viewport={"width": LOGIN_WIDTH, "height": LOGIN_HEIGHT},
                device_scale_factor=1,
                user_agent=UA_DEFAULT,
                locale="pt-BR",
                accept_downloads=False,
            )
            session.context = context
            await context.route("**/*", self._route_handler)
            page = await context.new_page()
            session.page = page
            context.on("page", lambda new_page: asyncio.create_task(
                self._on_new_page(session, new_page)
            ))
            await self._start_screencast(session, page)
            session._screenshot_task = asyncio.create_task(self._screenshot_loop(session))
            session.status = "waiting"
            session.url = START_URL
            session.event("status", status="waiting", label=session.label, url=session.url)
            session.ready.set()
            try:
                await page.goto(START_URL, wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:  # noqa: BLE001
                session.error = f"navegação inicial: {type(exc).__name__}"[:200]
                session.event("status", status="waiting", url=page.url or START_URL, notice=session.error)
            await self._poll_loop(session)
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            if session.status in ("starting", "waiting"):
                session.status = "failed"
                session.error = (str(exc) or type(exc).__name__)[:300]
                session.finished_at = time.time()
                session.event("failed", message=session.error)
                self.audit("login_browser_failed", session.error[:200])
        finally:
            if not session.ready.is_set():
                session.ready.set()
            await self._cleanup(session)
            if session.status in ("connected", "failed", "expired", "cancelled"):
                try:
                    asyncio.create_task(self._forget_later(session.id, 30.0))
                except Exception:  # noqa: BLE001
                    pass

    async def _poll_loop(self, session: LoginSession) -> None:
        last_status_at = 0.0
        while session.status == "waiting" and time.time() < session.expires_at:
            if await self._try_complete(session):
                return
            now = time.time()
            if now - last_status_at >= 1.0:
                last_status_at = now
                page = session.page
                url = ""
                title = ""
                if page is not None:
                    try:
                        url = page.url or ""
                    except Exception:  # noqa: BLE001
                        url = ""
                    try:
                        title = await page.title()
                    except Exception:  # noqa: BLE001
                        title = ""
                if url != session.url or title != session.title:
                    session.url = url[:600]
                    session.title = title[:160]
                    session.event("status", status="waiting", url=session.url, title=session.title)
            await asyncio.sleep(0.7)
        if session.status == "waiting":
            session.status = "expired"
            session.error = "tempo para concluir o login esgotado"
            session.finished_at = time.time()
            session.event("expired", message=session.error)
            self.audit("login_browser_timeout", session.label[:80])

    async def complete_now(self, session_id: str) -> LoginSession | None:
        session = self._sessions.get(session_id)
        if not session:
            return None
        if session.status == "waiting":
            await self._try_complete(session, force=True)
        return session

    async def _try_complete(self, session: LoginSession, force: bool = False) -> bool:
        async with session._complete_lock:
            if session.status != "waiting":
                return session.status == "connected"
            return await self._try_complete_locked(session, force=force)

    async def _try_complete_locked(self, session: LoginSession, force: bool = False) -> bool:
        context = session.context
        page = session.page
        if context is None or page is None:
            return False
        try:
            raw = await context.cookies()
        except Exception:  # noqa: BLE001
            return False
        by_name = {
            str(c.get("name")): str(c.get("value") or "")
            for c in raw or []
            if isinstance(c, dict) and c.get("name")
        }
        hatch_sess = by_name.get("hatch_sess") or ""
        if not hatch_sess:
            session.validation_error = "cookie hatch_sess ainda não apareceu"
            return False
        try:
            url = (page.url or "").lower()
        except Exception:  # noqa: BLE001
            url = ""
        if not force and any(marker in url for marker in (
            "/login", "/signup", "/auth", "accountscenter", "facebook.com/login",
            "instagram.com/accounts/login",
        )):
            session.validation_error = "página ainda está no fluxo de login"
            return False
        signature = hashlib.sha256(
            (hatch_sess + ":" + (by_name.get("hatch_vml") or "")).encode("utf-8")
        ).hexdigest()[:16]
        now = time.time()
        if (
            not force
            and signature == session._last_validation_sig
            and now - session._last_validation_at < 4.0
        ):
            return False
        session._last_validation_sig = signature
        session._last_validation_at = now
        cookies = _cookie_payload(raw)
        sealed = {"cookies": cookies, "user_agent": UA_DEFAULT, "proxy": None}
        try:
            result = await asyncio.to_thread(renew_session, sealed, False, 15.0, True)
        except MuseAuthError as exc:
            session.validation_error = str(exc)[:200]
            return False
        except Exception as exc:  # noqa: BLE001
            session.validation_error = f"{type(exc).__name__}: {exc}"[:200]
            return False
        if not result.get("ok"):
            session.validation_error = f"/api/session status={result.get('status')}"
            return False
        if session.status != "waiting":
            return False
        merged = _merge_cookie_values(
            cookies, result.get("cookies"), result.get("cookies_exp"),
        )
        payload: dict[str, Any] = {
            "provider": "muse",
            "source": "muse-router-login",
            "version": "0.9.0",
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "user_agent": UA_DEFAULT,
            "cookies": merged,
            "cookie_header": _cookie_header(merged),
        }
        if session.label:
            payload["account"] = {"label": session.label}
        try:
            account = await asyncio.to_thread(self.vault.save_account, payload)
            if account and account.get("id"):
                await asyncio.to_thread(self.vault.mark, account["id"], True, "")
                fresh = self.vault.get_account(account["id"])
                public = self.vault.public(fresh) if fresh else account
            else:
                public = account
        except Exception as exc:  # noqa: BLE001
            session.status = "failed"
            session.error = f"não consegui salvar a conta: {exc}"[:300]
            session.finished_at = time.time()
            session.event("failed", message=session.error)
            self.audit("login_browser_failed", session.error[:200])
            return True
        session.account = public
        session.status = "connected"
        session.error = ""
        session.validation_error = ""
        session.finished_at = time.time()
        session.event("connected", account=public)
        self.audit(
            "login_browser_ok",
            f"{session.label or (public or {}).get('label', '')} ({(public or {}).get('id', '')})",
        )
        return True

    async def _cleanup(self, session: LoginSession) -> None:
        if session.closed_resources:
            return
        session.closed_resources = True
        task = session._screenshot_task
        if task and not task.done():
            task.cancel()
        cdp = session.cdp
        if cdp is not None:
            try:
                await cdp.detach()
            except Exception:  # noqa: BLE001
                pass
        context = session.context
        session.context = None
        if context is not None:
            try:
                await context.close()
            except Exception:  # noqa: BLE001
                pass
        browser = session._browser
        session._browser = None
        if browser is not None:
            try:
                await browser.close()
            except Exception:  # noqa: BLE001
                pass
        pw = session._pw
        session._pw = None
        if pw is not None:
            try:
                await pw.stop()
            except Exception:  # noqa: BLE001
                pass
        session.page = None
        session.cdp = None
        for queue in list(session.subscribers):
            try:
                queue.put_nowait(("close", None))
            except Exception:  # noqa: BLE001
                pass

    async def handle_input(self, session_id: str, msg: dict[str, Any]) -> None:
        session = self._sessions.get(session_id)
        if not session or session.status != "waiting" or session.page is None:
            return
        if not isinstance(msg, dict):
            return
        session.last_activity = time.time()
        page = session.page
        kind = str(msg.get("type") or "").lower()
        try:
            if kind == "mouse":
                event = str(msg.get("event") or "").lower()
                x = _clamp(msg.get("x"), 0, max(0, session.frame_w - 1))
                y = _clamp(msg.get("y"), 0, max(0, session.frame_h - 1))
                button = str(msg.get("button") or "left").lower()
                if button not in ("left", "middle", "right"):
                    button = "left"
                try:
                    click_count = max(1, min(3, int(msg.get("clickCount") or 1)))
                except (TypeError, ValueError):
                    click_count = 1
                if event == "move":
                    await page.mouse.move(x, y)
                elif event == "down":
                    await page.mouse.move(x, y)
                    await page.mouse.down(button=button, click_count=click_count)
                elif event == "up":
                    await page.mouse.move(x, y)
                    await page.mouse.up(button=button, click_count=click_count)
                elif event == "click":
                    await page.mouse.click(x, y, button=button, click_count=click_count)
                elif event == "wheel":
                    await page.mouse.move(x, y)
                    dx = _clamp(msg.get("deltaX"), -500, 500)
                    dy = _clamp(msg.get("deltaY"), -500, 500)
                    await page.mouse.wheel(dx, dy)
            elif kind == "key":
                key = str(msg.get("key") or "")[:40]
                code = str(msg.get("code") or "")[:40]
                if not key or key in ("Shift", "Control", "Alt", "Meta", "AltGraph", "CapsLock"):
                    return
                mods: list[str] = []
                for item in msg.get("modifiers") or []:
                    if item in ("Alt", "Control", "Meta", "Shift"):
                        # No Chromium do servidor (Linux), Cmd do cliente equivale a Ctrl.
                        mods.append("Control" if item == "Meta" else item)
                shortcut = any(m in mods for m in ("Alt", "Control", "Meta"))
                if len(key) == 1 and not key.isspace() and not shortcut:
                    # Shift já vem refletido em event.key ("A", "@", ...).
                    await page.keyboard.insert_text(key)
                else:
                    name = "Space" if key in (" ", "Spacebar") else key
                    if shortcut and re.match(r"^[A-Za-z][A-Za-z0-9]{0,15}$", code):
                        name = code
                    elif shortcut and len(key) == 1:
                        name = key.lower()
                    combo = "+".join(mods + [name]) if mods else name
                    try:
                        await page.keyboard.press(combo)
                    except Exception:  # noqa: BLE001
                        if len(key) == 1 and not mods:
                            await page.keyboard.insert_text(key)
            elif kind == "text":
                text = str(msg.get("text") or "")
                if text:
                    await page.keyboard.insert_text(text[:MAX_INPUT_TEXT])
        except Exception:  # noqa: BLE001
            pass
