# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Cofre criptografado de sessões do muse.ai.

Guarda as cookies + cookie_header + user_agent de cada conta.
A chave vem de MUSE_ROUTER_KEY ou é gerada em data/.key (não versionar).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

DATA = Path(os.environ.get("MUSE_ROUTER_DATA_DIR") or (Path(__file__).resolve().parent / "data")).resolve()
DATA.mkdir(parents=True, exist_ok=True)
VAULT = DATA / "vault.json"
KEY_FILE = DATA / ".key"

_EPHEMERAL_AUTH_COOKIES = frozenset({
    "hatch_native_auth_csrf",
    "hatch_native_auth_state",
    "hatch_native_auth_temp",
    "hatch_native_auth_save_login",
    "hatch_native_auth_provider_sso",
    "hatch_native_auth_provider_disclosure",
    "hatch_native_auth_provider_completion",
    "oauth_csrf_token",
    "hatch_post_login_oauth_url",
})


def _load_key() -> bytes:
    env = os.environ.get("MUSE_ROUTER_KEY", "").strip()
    if env:
        # Deriva uma chave Fernet de 32 bytes a partir da string do env
        return base64.urlsafe_b64encode(hashlib.sha256(env.encode("utf-8")).digest())
    if KEY_FILE.exists():
        return KEY_FILE.read_bytes().strip()
    key = Fernet.generate_key()
    KEY_FILE.write_bytes(key)
    try:
        os.chmod(KEY_FILE, 0o600)
    except OSError:
        pass
    return key


class CookieVault:
    def __init__(self) -> None:
        self.key = _load_key()
        self.fernet = Fernet(self.key)
        self._data: dict[str, Any] = {"version": 1, "accounts": {}}
        self._load()

    def _load(self) -> None:
        if not VAULT.exists():
            self._save()
            return
        try:
            self._data = json.loads(VAULT.read_text(encoding="utf-8"))
        except Exception:
            # Não apaga um cofre possivelmente corrompido sem backup
            backup = VAULT.with_suffix(".corrupt.json")
            try:
                VAULT.replace(backup)
            except OSError:
                pass
            self._data = {"version": 1, "accounts": {}}
            self._save()

    def _save(self) -> None:
        tmp = VAULT.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(VAULT)

    @staticmethod
    def _expiry(cookies: list[dict[str, Any]]) -> float | None:
        # hatch_vml (~48h, renovado por /api/session) e hatch_sess (~30 dias,
        # renovado pelo One-Tap) definem a vida real da sessão. O menor dos dois
        # é o vencimento efetivo; cookies auxiliares (dpr, ps_l...) são ignorados.
        by_name = {
            c.get("name"): c.get("expirationDate")
            for c in cookies if isinstance(c, dict)
        }
        vals = []
        for name in ("hatch_vml", "hatch_sess"):
            if by_name.get(name):
                vals.append(float(by_name[name]))
        if vals:
            return min(vals)
        for name in ("hatch_native_auth_device", "hatch_gw"):
            if by_name.get(name):
                return float(by_name[name])
        aux = [float(v) for v in by_name.values() if v]
        return min(aux) if aux else None

    @staticmethod
    def _label(payload: dict[str, Any]) -> str:
        account = payload.get("account") or {}
        if isinstance(account, dict) and account.get("label"):
            return str(account["label"])
        return "Muse " + secrets.token_hex(3)

    @staticmethod
    def _sanitize_proxy(proxy: Any) -> dict[str, Any] | None:
        if not proxy:
            return None
        if isinstance(proxy, str):
            from urllib.parse import urlsplit, urlunsplit

            try:
                u = urlsplit(proxy)
                server = urlunsplit((u.scheme, u.hostname + (f":{u.port}" if u.port else ""), "", "", ""))
                return {
                    "server": server,
                    "username": u.username or "",
                    "has_password": bool(u.password),
                }
            except Exception:  # noqa: BLE001
                return {"server": str(proxy), "username": "", "has_password": False}
        if isinstance(proxy, dict):
            server = str(proxy.get("server") or "")
            return {
                "server": server,
                "username": str(proxy.get("username") or ""),
                "has_password": bool(proxy.get("password")),
            }
        return None

    def save_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        cookies = [
            c for c in (payload.get("cookies") or [])
            if isinstance(c, dict) and c.get("name") not in _EPHEMERAL_AUTH_COOKIES
        ]
        names = {c.get("name") for c in cookies if isinstance(c, dict)}
        if "hatch_sess" not in names:
            raise ValueError("hatch_sess ausente")

        account_id = "acc_" + secrets.token_hex(8)
        now = time.time()
        expires = self._expiry(cookies)
        sealed_obj = {
            "cookies": cookies,
            "cookie_header": payload.get("cookie_header") or "",
            "user_agent": payload.get("user_agent") or "",
            "captured_at": payload.get("captured_at") or "",
            "proxy": payload.get("proxy") or None,
        }
        sealed = self.fernet.encrypt(json.dumps(sealed_obj, ensure_ascii=False).encode("utf-8")).decode("ascii")
        account = {
            "id": account_id,
            "label": self._label(payload),
            "created_at": now,
            "updated_at": now,
            "last_used_at": None,
            "last_keepalive_at": None,
            "expires_at": expires,
            "cookie_names": sorted(names),
            "sealed": sealed,
            "enabled": True,
            "ok": None,
            "note": "",
            "proxy": self._sanitize_proxy(payload.get("proxy")),
        }
        self._data.setdefault("accounts", {})[account_id] = account
        self._save()
        return self.public(account)

    def list_accounts(self) -> list[dict[str, Any]]:
        return [self.public(a) for a in self._data.get("accounts", {}).values()]

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        return self._data.get("accounts", {}).get(account_id)

    def pick_account(self, account_id: str | None = None) -> dict[str, Any] | None:
        accounts = self._data.get("accounts", {})
        if account_id:
            return accounts.get(account_id)
        live = [a for a in accounts.values() if a.get("enabled", True)]
        if not live:
            return None
        return sorted(live, key=lambda a: (a.get("last_used_at") or 0, a.get("created_at", 0)))[0]

    def set_proxy(self, account_id: str, proxy: Any) -> dict[str, Any] | None:
        account = self.get_account(account_id)
        if not account:
            return None
        sealed = self.unseal(account)
        sealed["proxy"] = proxy or None
        account["sealed"] = self.fernet.encrypt(
            json.dumps(sealed, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
        account["proxy"] = self._sanitize_proxy(proxy)
        account["updated_at"] = time.time()
        self._save()
        return self.public(account)

    def mark(self, account_id: str, ok: bool | None, note: str = "") -> None:
        account = self.get_account(account_id)
        if not account:
            return
        if ok is not None:
            account["ok"] = ok
        if ok is True and not note:
            account["note"] = ""
        elif note:
            account["note"] = note[:300]
        account["updated_at"] = time.time()
        self._save()

    def set_enabled(self, account_id: str, enabled: bool) -> dict[str, Any] | None:
        account = self.get_account(account_id)
        if not account:
            return None
        account["enabled"] = bool(enabled)
        account["updated_at"] = time.time()
        self._save()
        return self.public(account)

    def update_meta(self, account_id: str, label: str | None = None,
                    enabled: bool | None = None) -> dict[str, Any] | None:
        account = self.get_account(account_id)
        if not account:
            return None
        if label is not None:
            account["label"] = str(label)[:120]
        if enabled is not None:
            account["enabled"] = bool(enabled)
        account["updated_at"] = time.time()
        self._save()
        return self.public(account)

    def set_quota(self, account_id: str, quota: dict[str, Any]) -> None:
        account = self.get_account(account_id)
        if not account:
            return
        account["quota"] = quota
        account["quota_checked_at"] = time.time()
        self._save()

    def unseal(self, account: dict[str, Any]) -> dict[str, Any]:
        try:
            raw = self.fernet.decrypt(account["sealed"].encode("ascii"))
            return json.loads(raw.decode("utf-8"))
        except (InvalidToken, KeyError, ValueError) as e:
            raise ValueError("não consegui abrir o cofre desta conta: " + str(e))

    def touch(self, account: dict[str, Any]) -> None:
        account["last_used_at"] = time.time()
        self._save()

    def update_cookies(
        self,
        account_id: str,
        cookie_values: dict[str, str],
        cookie_expires: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        """Mescla cookies rotacionados pelo muse.ai no cofre e revalida a validade.

        O muse.ai renova `hatch_vml` (~2 dias) e às vezes `hatch_sess` (~30 dias)
        a cada acesso. Persistir esses valores é o que mantém a conta viva sem
        pedir para o usuário reimportar.
        """
        account = self.get_account(account_id)
        if not account:
            return None
        sealed = self.unseal(account)
        cookies = [dict(c) for c in sealed.get("cookies") or [] if isinstance(c, dict)]
        by_name = {c.get("name"): c for c in cookies}
        expires_map = cookie_expires or {}
        changed = False

        for name, value in (cookie_values or {}).items():
            if not name or not value or name in _EPHEMERAL_AUTH_COOKIES:
                continue
            exp = expires_map.get(name)
            if name in by_name:
                cur = by_name[name]
                if cur.get("value") != value:
                    cur["value"] = value
                    changed = True
                if exp:
                    if int(cur.get("expirationDate") or 0) != int(exp):
                        cur["expirationDate"] = int(exp)
                        changed = True
            else:
                cookies.append({
                    "name": name,
                    "value": value,
                    "domain": "muse.ai" if name.startswith("__Host-") else ".muse.ai",
                    "path": "/",
                    "expirationDate": int(exp) if exp else None,
                    "httpOnly": name.startswith("hatch_") or name.startswith("__Host-"),
                    "secure": True,
                    "sameSite": "lax",
                })
                changed = True

        if not changed:
            account["last_keepalive_at"] = time.time()
            self._save()
            return self.public(account)

        sealed["cookies"] = cookies
        sealed["cookie_header"] = "; ".join(
            f"{c['name']}={c['value']}" for c in cookies if c.get("value")
        )
        account["sealed"] = self.fernet.encrypt(
            json.dumps(sealed, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
        account["cookie_names"] = sorted({c.get("name") for c in cookies if c.get("name")})
        account["expires_at"] = self._expiry(cookies)
        account["updated_at"] = time.time()
        account["last_keepalive_at"] = time.time()
        self._save()
        return self.public(account)

    def delete_account(self, account_id: str) -> bool:
        accounts = self._data.get("accounts", {})
        if account_id not in accounts:
            return False
        del accounts[account_id]
        self._save()
        return True

    @staticmethod
    def public(account: dict[str, Any]) -> dict[str, Any]:
        expires = account.get("expires_at")
        expired = bool(expires and expires < time.time())
        return {
            "id": account.get("id"),
            "label": account.get("label"),
            "created_at": account.get("created_at"),
            "updated_at": account.get("updated_at"),
            "last_used_at": account.get("last_used_at"),
            "last_keepalive_at": account.get("last_keepalive_at"),
            "expires_at": expires,
            "expired": expired,
            "cookie_names": account.get("cookie_names", []),
            "enabled": account.get("enabled", True),
            "ok": account.get("ok"),
            "note": account.get("note", ""),
            "proxy": account.get("proxy"),
            "quota": account.get("quota"),
            "quota_checked_at": account.get("quota_checked_at"),
        }
