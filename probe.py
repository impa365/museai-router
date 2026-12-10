# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Abre o muse.ai headless com a conta do cofre e salva screenshot/HTML."""
from __future__ import annotations

import sys

from muse_client import PlaywrightClient
from vault import CookieVault

vault = CookieVault()
accounts = vault.list_accounts()
if len(sys.argv) > 1:
    ACCOUNT_ID = sys.argv[1]
elif accounts:
    ACCOUNT_ID = accounts[0]["id"]
else:
    print("nenhuma conta no cofre; importe pela extensão primeiro")
    raise SystemExit(1)

account = vault.get_account(ACCOUNT_ID)
if not account:
    print("conta não encontrada:", ACCOUNT_ID)
    print("contas:", [a["id"] for a in accounts])
    raise SystemExit(1)

sealed = vault.unseal(account)
print("abrindo muse.ai headless para", account["id"], account["label"])
client = PlaywrightClient()
result = client.probe(account, sealed)
print(result)
