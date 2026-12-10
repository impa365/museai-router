# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Gera os prints do README a partir do router local.

Requer o router rodando em 127.0.0.1:8787 e a senha em data/admin_password.txt.
Cria uma API key de demonstração, tira os prints e remove a key no final.
"""
from __future__ import annotations

import time
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

BASE = Path(__file__).resolve().parent.parent
OUT = BASE / "docs" / "screenshots"
OUT.mkdir(parents=True, exist_ok=True)
URL = "http://127.0.0.1:8787"
PASSWORD = (BASE / "data" / "admin_password.txt").read_text(encoding="utf-8").strip()


def admin_session() -> requests.Session:
    session = requests.Session()
    response = session.post(URL + "/admin/login", json={"password": PASSWORD}, timeout=15)
    response.raise_for_status()
    return session


def create_demo_key(session: requests.Session) -> str | None:
    accounts = session.get(URL + "/accounts", timeout=15).json()["accounts"]
    if not accounts:
        return None
    response = session.post(
        URL + "/admin/keys",
        headers={"X-Muse-CSRF": "1"},
        json={
            "name": "Cursor · João",
            "allowed_accounts": [accounts[0]["id"]],
            "models": ["muse-spark", "muse-image"],
        },
        timeout=15,
    )
    response.raise_for_status()
    return response.json()["key"]["id"]


def main() -> None:
    session = admin_session()
    demo_key = create_demo_key(session)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)

            # Login sem sessão
            clean = browser.new_context(viewport={"width": 1440, "height": 1000})
            page = clean.new_page()
            page.goto(URL + "/admin", wait_until="networkidle", timeout=30000)
            page.screenshot(path=str(OUT / "07-login.png"), full_page=True)
            clean.close()

            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            page = context.new_page()
            page.goto(URL + "/admin", wait_until="networkidle", timeout=30000)
            page.fill("#password", PASSWORD)
            page.click("#loginForm button[type=submit]")
            page.wait_for_timeout(1800)
            page.wait_for_selector("#view-dashboard", state="visible", timeout=10000)

            page.screenshot(path=str(OUT / "01-dashboard.png"), full_page=True)

            page.click("button[data-view=accounts]")
            page.wait_for_timeout(500)
            page.screenshot(path=str(OUT / "02-contas.png"), full_page=True)

            page.click("button[data-view=keys]")
            page.wait_for_timeout(500)
            page.screenshot(path=str(OUT / "03-api-keys.png"), full_page=True)

            page.click("button[data-view=security]")
            page.wait_for_timeout(700)
            page.screenshot(path=str(OUT / "04-seguranca.png"), full_page=True)

            page.click("button[data-view=media]")
            page.wait_for_timeout(500)
            page.screenshot(path=str(OUT / "05-galeria.png"), full_page=True)

            donate = context.new_page()
            donate.goto(URL + "/donate", wait_until="networkidle", timeout=30000)
            donate.wait_for_timeout(800)
            donate.screenshot(path=str(OUT / "06-doacao-pix.png"), full_page=True)

            context.close()
            browser.close()
    finally:
        if demo_key:
            session.delete(
                URL + "/admin/keys/" + demo_key,
                headers={"X-Muse-CSRF": "1"},
                timeout=15,
            )
    print("prints gerados em", OUT)


if __name__ == "__main__":
    main()
