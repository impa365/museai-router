# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Servidor de teste do login remoto: app real + navegador falso.

Uso (interno dos testes):
  MUSE_ROUTER_MODE=mock MUSE_ROUTER_DATA_DIR=<tmp> ... \
  python tools/fake_login_runner.py <porta>

Substitui apenas o navegador do RemoteLoginManager e a validação
`renew_session`; o resto (rotas, WebSocket, cofre, painel) é o código real.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw

import remote_login
import app as appmod

LOG_PATH = os.environ.get("MUSE_FAKE_LOGIN_LOG", "")


def log_event(event: str, **data) -> None:
    if not LOG_PATH:
        return
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "kind": event, **data}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _make_jpeg() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (320, 200), (12, 14, 22))
    draw = ImageDraw.Draw(img)
    draw.rectangle([18, 18, 302, 182], outline=(139, 92, 246), width=3)
    draw.text((36, 84), "muse.ai fake login", fill=(230, 232, 240))
    img.save(buf, "JPEG", quality=72)
    return buf.getvalue()


JPEG = _make_jpeg()


class FakeMouse:
    def __init__(self, page: "FakePage") -> None:
        self.page = page

    def _note(self, text: str) -> None:
        self.page._title = text
        log_event("input", input_type="mouse", value=text)

    async def move(self, x: float, y: float) -> None:
        self._note(f"mouse move {x:.0f},{y:.0f}")

    async def down(self, button: str = "left", click_count: int = 1) -> None:
        self._note(f"mouse down {button}")

    async def up(self, button: str = "left", click_count: int = 1) -> None:
        self._note(f"mouse up {button}")

    async def click(self, x: float, y: float, button: str = "left", click_count: int = 1) -> None:
        self._note(f"mouse click {x:.0f},{y:.0f} {button}")

    async def wheel(self, delta_x: float, delta_y: float) -> None:
        self._note(f"mouse wheel {delta_x:.0f},{delta_y:.0f}")


class FakeKeyboard:
    def __init__(self, page: "FakePage") -> None:
        self.page = page

    async def insert_text(self, text: str) -> None:
        self.page._title = f"text {text}"
        log_event("input", input_type="text", value=text)
        if "senha-fake" in text:
            self.page.logged_in = True
            self.page.url = "https://muse.ai/workspace"
            self.page._title = "Workspace"
            await self.page.emit_frame()

    async def press(self, combo: str) -> None:
        self.page._title = f"key {combo}"
        log_event("input", input_type="key", value=combo)


class FakeCDP:
    def __init__(self, page: "FakePage") -> None:
        self.page = page
        self.callback = None
        self.sent: list[str] = []
        self.detached = False

    async def send(self, method: str, params: dict | None = None) -> None:
        self.sent.append(method)
        if method == "Page.startScreencast":
            asyncio.create_task(self._emit())
        elif method == "Page.screencastFrameAck":
            log_event("ack", session_id=(params or {}).get("sessionId"))

    async def _emit(self) -> None:
        await asyncio.sleep(0.05)
        if self.callback:
            self.callback({
                "data": base64.b64encode(JPEG).decode("ascii"),
                "sessionId": 7,
                "metadata": {"deviceWidth": 1280, "deviceHeight": 800},
            })

    def on(self, event: str, callback) -> None:
        if event == "Page.screencastFrame":
            self.callback = callback

    async def detach(self) -> None:
        self.detached = True
        log_event("cdp_detached")


class FakePage:
    def __init__(self) -> None:
        self.url = "https://muse.ai/"
        self._title = "muse.ai"
        self.logged_in = False
        self.cdp: FakeCDP | None = None
        self.mouse = FakeMouse(self)
        self.keyboard = FakeKeyboard(self)

    async def goto(self, url: str, **_kwargs) -> None:
        self.url = url

    def is_closed(self) -> bool:
        return False

    def on(self, _event: str, _callback) -> None:
        pass

    async def title(self) -> str:
        return self._title

    async def screenshot(self, **_kwargs) -> bytes:
        return JPEG

    async def emit_frame(self) -> None:
        if self.cdp and self.cdp.callback:
            self.cdp.callback({
                "data": base64.b64encode(JPEG).decode("ascii"),
                "sessionId": 8,
                "metadata": {"deviceWidth": 1280, "deviceHeight": 800},
            })


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.pages: list[FakePage] = []
        self.closed = False
        self.routes: list[str] = []
        self.listeners: dict[str, list] = {}

    def on(self, event: str, callback) -> None:
        self.listeners.setdefault(event, []).append(callback)

    async def route(self, pattern: str, _handler) -> None:
        self.routes.append(pattern)

    async def new_page(self) -> FakePage:
        if self.page not in self.pages:
            self.pages.append(self.page)
        return self.page

    async def new_cdp_session(self, _page) -> FakeCDP:
        self.page.cdp = FakeCDP(self.page)
        return self.page.cdp

    async def cookies(self) -> list[dict]:
        if not self.page.logged_in:
            return []
        now = time.time()
        return [
            {
                "name": "hatch_sess", "value": "sess-fake-123", "domain": ".muse.ai",
                "path": "/", "expires": now + 30 * 86400, "httpOnly": True,
                "secure": True, "sameSite": "lax",
            },
            {
                "name": "hatch_vml", "value": "vml-fake-123", "domain": ".muse.ai",
                "path": "/", "expires": now + 2 * 86400, "httpOnly": True,
                "secure": True, "sameSite": "lax",
            },
            {
                "name": "c_user", "value": "facebook-secret", "domain": ".facebook.com",
                "path": "/", "expires": now + 86400, "httpOnly": True,
                "secure": True, "sameSite": "lax",
            },
        ]

    async def close(self) -> None:
        self.closed = True
        log_event("context_closed")


class FakeBrowser:
    def __init__(self) -> None:
        self.context: FakeContext | None = None
        self.closed = False

    async def new_context(self, **_kwargs) -> FakeContext:
        self.context = FakeContext(FakePage())
        log_event("new_context")
        return self.context

    async def close(self) -> None:
        self.closed = True
        log_event("browser_closed")


class FakePW:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True
        log_event("pw_stopped")


async def launcher():
    log_event("launch")
    return FakePW(), FakeBrowser()


def fake_renew(sealed, wake_vm=True, timeout=15.0, allow_one_tap=True):
    names = [c.get("name") for c in sealed.get("cookies") or [] if isinstance(c, dict)]
    log_event("renew", cookies=names, wake_vm=wake_vm, allow_one_tap=allow_one_tap)
    now = int(time.time())
    return {
        "ok": True,
        "status": 200,
        "cookies": {"hatch_vml": "vml-fresh-456", "hatch_sess": "sess-fresh-456"},
        "cookies_exp": {"hatch_vml": now + 3600, "hatch_sess": now + 86400},
        "changed": True,
    }


remote_login.renew_session = fake_renew
appmod.LOGIN_MANAGER = remote_login.RemoteLoginManager(
    appmod.vault, audit=appmod._audit, launcher=launcher,
)


if __name__ == "__main__":
    import uvicorn

    port = int(sys.argv[1])
    uvicorn.run(appmod.app, host="127.0.0.1", port=port, log_level="warning")
