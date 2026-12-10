# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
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
    print("conta não encontrada")
    raise SystemExit(1)
client = PlaywrightClient()
client.bind_vault(vault)
print("enviando para", account["label"])
result = client.complete(account, "Responda apenas: teste router ok")
print("RESULT:", result)
