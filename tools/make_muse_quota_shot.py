# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Captura o painel de quota do muse.ai para o README."""
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from playwright.sync_api import sync_playwright

from muse_client import (
    THREAD_URL,
    _QUOTA_DIALOG_JS,
    _QUOTA_MENU_JS,
    _QUOTA_OPEN_JS,
    storage_state_from,
)
from vault import CookieVault

OUT = BASE / "docs" / "screenshots" / "08-muse-quota.png"


def main() -> None:
    vault = CookieVault()
    account = vault.list_accounts()[0]
    sealed = vault.unseal(vault.get_account(account["id"]))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            storage_state=storage_state_from(sealed),
            user_agent=sealed.get("user_agent") or None,
            viewport={"width": 1440, "height": 1000},
        )
        page = context.new_page()
        page.goto(THREAD_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("textarea", timeout=60000)
        page.wait_for_timeout(4000)
        page.locator('[data-testid="hatch-dock-more"]').first.click(timeout=10000)
        page.wait_for_timeout(900)
        for _ in range(30):
            if page.evaluate(_QUOTA_MENU_JS):
                break
            page.wait_for_timeout(200)
        page.wait_for_timeout(2500)
        for _ in range(30):
            text = page.evaluate(_QUOTA_DIALOG_JS) or ""
            if "used" in text.lower() or "usado" in text.lower():
                break
            page.wait_for_timeout(500)
        page.wait_for_timeout(1200)
        page.screenshot(path=str(OUT), full_page=False)
        print("salvo", OUT)
        context.close()
        browser.close()


if __name__ == "__main__":
    main()
