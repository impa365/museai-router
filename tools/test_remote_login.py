#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Testes da v0.9.0 — login remoto pelo painel (navegador efêmero).

Sobe o app real em modo mock com um navegador falso (tools/fake_login_runner.py):
- autenticação/CSRF/ticket do WebSocket;
- screencast (JPEG), mouse, teclado, colar texto;
- detecção automática da sessão, validação, cofre e limpeza do navegador;
- cancelamento e sessão única;
- smoke de UI com Playwright (se o Chromium local estiver disponível).

Uso: python tools/test_remote_login.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import requests
from websockets.sync.client import connect

RAIZ = Path(__file__).resolve().parent.parent
RUNNER = RAIZ / "tools" / "fake_login_runner.py"
PASSWORD = "senha-remota-e2e-123"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def parse_events(path: str) -> list[dict]:
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out


def wait_for(predicate, timeout: float = 8.0, interval: float = 0.1, label: str = "condição"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"tempo esgotado esperando {label}")


def read_until(ws, predicate, timeout: float = 8.0):
    deadline = time.time() + timeout
    events: list[dict] = []
    frames = 0
    while time.time() < deadline:
        try:
            msg = ws.recv(timeout=max(0.05, deadline - time.time()))
        except TimeoutError:
            break
        if isinstance(msg, bytes):
            frames += 1
            continue
        try:
            obj = json.loads(msg)
        except ValueError:
            continue
        events.append(obj)
        if predicate(obj):
            return obj, events, frames
    raise AssertionError(f"evento não chegou; parciais={events[-8:]}; frames={frames}")


def expect_ws_rejected(url: str, headers: dict | None = None) -> None:
    try:
        ws = connect(
            url, additional_headers=headers or {}, proxy=None,
            open_timeout=5, max_size=4 * 1024 * 1024,
        )
    except Exception:
        return
    try:
        ws.recv(timeout=1.5)
    except Exception:
        pass
    finally:
        try:
            ws.close()
        except Exception:
            pass
    raise AssertionError("WebSocket deveria ter sido rejeitado")


def open_ws(base: str, ws_path: str, ticket: str, cookie: str):
    url = base.replace("http://", "ws://") + ws_path + "?ticket=" + quote(ticket)
    return connect(
        url, additional_headers={"Cookie": cookie}, proxy=None,
        open_timeout=5, max_size=4 * 1024 * 1024, legacy=True,
    )


def session_cookie(session: requests.Session) -> str:
    return "; ".join(f"{c.name}={c.value}" for c in session.cookies)


def test_helpers() -> None:
    if str(RAIZ) not in sys.path:
        sys.path.insert(0, str(RAIZ))
    import remote_login as rl

    assert rl._allowed_url("https://muse.ai/")
    assert rl._allowed_url("https://muse.ai/login?next=/")
    assert rl._allowed_url("https://accounts.google.com/o/oauth2/auth")
    assert rl._allowed_url("https://challenges.cloudflare.com/turnstile")
    assert rl._allowed_url("about:blank")
    assert not rl._allowed_url("https://evil.example/")
    assert not rl._allowed_url("https://muse.ai.evil.example/")
    assert not rl._allowed_url("https://evil-muse.ai/")
    assert not rl._allowed_url("file:///etc/passwd")
    assert not rl._allowed_url("http://muse.ai/")

    payload = rl._cookie_payload([
        {"name": "hatch_sess", "value": "s1", "domain": ".muse.ai", "path": "/",
         "expires": 4102444800.0, "httpOnly": True, "secure": True, "sameSite": "Lax"},
        {"name": "c_user", "value": "fb", "domain": ".facebook.com", "path": "/",
         "expires": 4102444800.0, "httpOnly": True, "secure": True, "sameSite": "None"},
        {"name": "__Host-x", "value": "h", "domain": "muse.ai", "path": "/"},
        {"name": "empty", "value": "", "domain": ".muse.ai"},
    ])
    names = [c["name"] for c in payload]
    assert names == ["hatch_sess", "__Host-x"], names
    assert payload[0]["expirationDate"] == 4102444800
    assert payload[0]["sameSite"] == "lax"
    merged = rl._merge_cookie_values(
        payload, {"hatch_vml": "v1", "hatch_sess": "s2"},
        {"hatch_vml": 4102444900, "hatch_sess": 4102444801},
    )
    by_name = {c["name"]: c for c in merged}
    assert by_name["hatch_sess"]["value"] == "s2"
    assert by_name["hatch_sess"]["expirationDate"] == 4102444801
    assert by_name["hatch_vml"]["domain"] == ".muse.ai"
    assert "c_user" not in by_name
    header = rl._cookie_header(merged)
    assert "hatch_sess=s2" in header and "c_user" not in header


def test_http_and_ws(base: str, log_path: str) -> None:
    # Rotas estáticas novas
    admin_html = requests.get(base + "/admin", timeout=5).text
    assert 'id="loginModal"' in admin_html and "Conectar pelo navegador" in admin_html
    admin_js = requests.get(base + "/admin/assets/admin.js", timeout=5).text
    assert "connectLoginSocket" in admin_js and "login-browser/start" in admin_js
    admin_css = requests.get(base + "/admin/assets/admin.css", timeout=5).text
    assert ".login-viewport" in admin_css

    # Sem login: 401
    r = requests.post(base + "/admin/login-browser/start", json={"label": "x"}, timeout=5)
    assert r.status_code == 401, r.text
    r = requests.get(base + "/admin/login-browser/sessions", timeout=5)
    assert r.status_code == 401, r.text

    s = requests.Session()
    r = s.post(base + "/admin/login", json={"password": PASSWORD}, timeout=5)
    assert r.status_code == 200 and r.json()["ok"], r.text
    cookie = session_cookie(s)
    csrf = {"X-Muse-CSRF": "1"}

    # Sem CSRF: 403
    r = s.post(base + "/admin/login-browser/start", json={"label": "SemCSRF"}, timeout=5)
    assert r.status_code == 403, r.text

    # Inicia sessão com navegador falso
    r = s.post(
        base + "/admin/login-browser/start", headers=csrf,
        json={"label": "Backend"}, timeout=20,
    )
    assert r.status_code == 200, r.text
    start = r.json()
    assert start["ok"] and start["ticket"] and start["ws_path"]
    session_id = start["session"]["id"]
    ws_path = start["ws_path"]
    ticket = start["ticket"]

    # WebSocket rejeita sem cookie e com ticket errado
    expect_ws_rejected(base.replace("http://", "ws://") + ws_path + "?ticket=" + quote(ticket))
    expect_ws_rejected(
        base.replace("http://", "ws://") + ws_path + "?ticket=" + quote("errado"),
        {"Cookie": cookie},
    )

    ws = open_ws(base, ws_path, ticket, cookie)
    try:
        hello, _, _ = read_until(ws, lambda e: e.get("type") == "hello", timeout=5)
        assert hello["session"]["id"] == session_id
        assert hello["session"]["label"] == "Backend"
        # screencast chega como binário JPEG
        got_frame = False
        deadline = time.time() + 5
        while time.time() < deadline and not got_frame:
            msg = ws.recv(timeout=3)
            if isinstance(msg, bytes):
                assert msg[:2] == b"\xff\xd8" and len(msg) > 200
                got_frame = True
        assert got_frame, "nenhum quadro JPEG recebido"

        # mouse é limitado à área do quadro (1280x800) e repassado
        ws.send(json.dumps({"type": "mouse", "event": "move", "x": 99999, "y": 99999}))
        status, _, frames = read_until(
            ws,
            lambda e: e.get("type") == "status" and "mouse move 1279,799" in (e.get("title") or ""),
            timeout=6,
        )
        assert status.get("url", "").startswith("https://muse.ai/")

        # atalho com modificador usa o code (KeyA) e mantém Control
        ws.send(json.dumps({
            "type": "key", "key": "a", "code": "KeyA", "modifiers": ["Control"],
        }))
        read_until(
            ws,
            lambda e: e.get("type") == "status" and e.get("title") == "key Control+KeyA",
            timeout=6,
        )

        # caractere simples usa insert_text (preserva Shift/acentos do event.key)
        ws.send(json.dumps({"type": "key", "key": "b", "code": "KeyB", "modifiers": []}))
        read_until(
            ws,
            lambda e: e.get("type") == "status" and e.get("title") == "text b",
            timeout=6,
        )

        # mouse down/up e wheel também são aceitos
        ws.send(json.dumps({"type": "mouse", "event": "down", "x": 10, "y": 20, "button": "left"}))
        ws.send(json.dumps({"type": "mouse", "event": "up", "x": 10, "y": 20, "button": "left"}))
        ws.send(json.dumps({"type": "mouse", "event": "wheel", "x": 10, "y": 20, "deltaX": -3, "deltaY": 120}))

        # texto "digita" a senha no navegador falso -> login detectado
        ws.send(json.dumps({"type": "text", "text": "senha-fake"}))
        connected, events, _ = read_until(ws, lambda e: e.get("type") == "connected", timeout=8)
        account = connected["account"]
        assert account["label"] == "Backend", account
        assert account["ok"] is True and account["enabled"] is True
        # cookies de outros domínios (facebook) não entram no cofre
        names = set(account.get("cookie_names") or [])
        assert "hatch_sess" in names and "hatch_vml" in names
        assert "c_user" not in names, names
    finally:
        ws.close()

    # Conta persistida no cofre e visível na API admin
    accounts = s.get(base + "/accounts", timeout=5).json()["accounts"]
    found = [a for a in accounts if a["id"] == account["id"]]
    assert found and "c_user" not in set(found[0].get("cookie_names") or []), accounts
    # Navegador efêmero foi encerrado
    wait_for(
        lambda: any(e["kind"] == "context_closed" for e in parse_events(log_path))
        and any(e["kind"] == "browser_closed" for e in parse_events(log_path))
        and any(e["kind"] == "pw_stopped" for e in parse_events(log_path)),
        timeout=6, label="limpeza do navegador",
    )
    renews = [e for e in parse_events(log_path) if e["kind"] == "renew"]
    assert renews and "c_user" not in renews[-1]["cookies"], renews[-1]
    assert "hatch_sess" in renews[-1]["cookies"]
    inputs = [e for e in parse_events(log_path) if e["kind"] == "input"]
    assert any(e.get("input_type") == "mouse" and "mouse move 1279,799" in e.get("value", "") for e in inputs)
    assert any(e.get("input_type") == "key" and e.get("value") == "Control+KeyA" for e in inputs)
    assert any(e.get("input_type") == "text" and e.get("value") == "senha-fake" for e in inputs)

    # Auditoria registrou início e conclusão
    audit = s.get(base + "/admin/audit", timeout=5).json()["lines"]
    assert any("login_browser_start" in line for line in audit)
    assert any("login_browser_ok" in line for line in audit)
    assert not any("senha-fake" in line for line in audit)

    # Cancelamento: navegador é fechado e nenhuma conta nova surge
    before = len(s.get(base + "/accounts", timeout=5).json()["accounts"])
    r = s.post(
        base + "/admin/login-browser/start", headers=csrf,
        json={"label": "Cancelar"}, timeout=20,
    )
    assert r.status_code == 200, r.text
    cancel_start = r.json()
    ws2 = open_ws(base, cancel_start["ws_path"], cancel_start["ticket"], cookie)
    try:
        read_until(ws2, lambda e: e.get("type") == "hello", timeout=5)
        r = s.post(
            base + "/admin/login-browser/" + cancel_start["session"]["id"] + "/cancel",
            headers=csrf, timeout=10,
        )
        assert r.status_code == 200, r.text
        event, _, _ = read_until(
            ws2,
            lambda e: e.get("type") in ("cancelled", "closed"),
            timeout=6,
        )
        assert event.get("type") == "cancelled" or event.get("status") == "cancelled", event
    finally:
        ws2.close()
    time.sleep(0.3)
    after = len(s.get(base + "/accounts", timeout=5).json()["accounts"])
    assert after == before, (before, after)
    closed_contexts = [e for e in parse_events(log_path) if e["kind"] == "context_closed"]
    assert len(closed_contexts) >= 2

    # Apenas uma sessão ativa por vez: iniciar a segunda cancela a primeira
    r1 = s.post(
        base + "/admin/login-browser/start", headers=csrf,
        json={"label": "Primeira"}, timeout=20,
    )
    assert r1.status_code == 200, r1.text
    first_id = r1.json()["session"]["id"]
    r2 = s.post(
        base + "/admin/login-browser/start", headers=csrf,
        json={"label": "Segunda"}, timeout=20,
    )
    assert r2.status_code == 200, r2.text
    second_id = r2.json()["session"]["id"]
    sessions = s.get(base + "/admin/login-browser/sessions", timeout=5).json()["sessions"]
    by_id = {item["id"]: item for item in sessions}
    assert by_id[first_id]["status"] == "cancelled", by_id.get(first_id)
    assert by_id[second_id]["status"] in ("starting", "waiting"), by_id.get(second_id)
    s.post(
        base + "/admin/login-browser/" + second_id + "/cancel", headers=csrf, timeout=10,
    )


def test_ui(base: str) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover
        print(f"  [skip] Playwright indisponível para UI: {exc}")
        return
    shot_path = os.environ.get("MUSE_TEST_SCREENSHOT", "")
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch()
    except Exception as exc:  # pragma: no cover
        print(f"  [skip] Chromium indisponível para UI: {exc}")
        return
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(base + "/admin")
        page.fill("#password", PASSWORD)
        page.click("#loginForm button[type=submit]")
        page.wait_for_selector("#app:not(.hidden)", timeout=10000)
        page.click('.nav-item[data-view="accounts"]')
        page.click("#connectBrowser")
        page.wait_for_selector("#loginModal:not(.hidden)", timeout=5000)
        assert page.locator("#loginSetup").is_visible()
        page.fill("#loginLabel", "Conta UI")
        page.click("#loginStart")
        page.wait_for_selector("#loginStage:not(.hidden)", timeout=15000)
        page.wait_for_function(
            "() => { const img = document.querySelector('#loginFrame'); return img && img.naturalWidth > 0; }",
            timeout=15000,
        )
        page.wait_for_function(
            "() => (document.querySelector('#loginStatus').textContent || '').includes('vivo')",
            timeout=10000,
        )
        # mouse e teclado via tela
        box = page.locator("#loginViewport").bounding_box()
        assert box and box["width"] > 200 and box["height"] > 100, box
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.locator("#loginViewport").focus()
        page.keyboard.type("abc")
        # colar texto: dispara o login falso e a conta é salva
        page.fill("#loginPaste", "senha-fake")
        page.click("#loginPasteBtn")
        if shot_path:
            try:
                page.screenshot(path=shot_path)
            except Exception:
                pass
        page.wait_for_function(
            "() => document.querySelector('#loginModal').classList.contains('hidden')",
            timeout=15000,
        )
        page.wait_for_selector("#accountsList .account-card:has-text('Conta UI')", timeout=10000)
        assert not page_errors, page_errors
    finally:
        try:
            browser.close()
        except Exception:
            pass
        try:
            pw.stop()
        except Exception:
            pass


def main() -> None:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    tmp = tempfile.mkdtemp(prefix="muse-login-e2e-")
    log_path = os.path.join(tmp, "fake-login.jsonl")
    uvicorn_log = os.path.join(tmp, "uvicorn.log")
    env = os.environ.copy()
    env.update({
        "MUSE_ROUTER_MODE": "mock",
        "MUSE_ROUTER_DATA_DIR": tmp,
        "MUSE_ROUTER_ADMIN_PASSWORD": PASSWORD,
        "MUSE_ROUTER_PUBLIC_BASE": base,
        "MUSE_ROUTER_HARDEN_DATA": "0",
        "MUSE_FAKE_LOGIN_LOG": log_path,
    })
    log = open(uvicorn_log, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", str(RUNNER), str(port)],
        cwd=str(RAIZ), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(120):
            try:
                if requests.get(base + "/health", timeout=2).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("servidor de teste não subiu:\n" + Path(uvicorn_log).read_text(encoding="utf-8", errors="replace"))
        health = requests.get(base + "/health", timeout=5).json()
        assert health["version"] == "0.9.0", health
        test_helpers()
        print("[1/3] HTTP, WebSocket e navegador falso...", flush=True)
        test_http_and_ws(base, log_path)
        print("  ok")
        print("[2/3] Smoke da UI do painel...", flush=True)
        test_ui(base)
        print("  ok")
        print("[3/3] Tudo certo (v0.9.0).", flush=True)
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
