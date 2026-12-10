# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""API keys com escopo de contas e modelos.

Inspirado no modelo do 9router: cada key pode ser restrita a um subconjunto
de contas (conexões). Se a conta permitida estiver ocupada/indisponível, a
requisição falha em vez de vazar para outra conta.

A chave bruta só é devolvida na criação/rotação; o disco guarda apenas o hash.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Any

ALLOWED_MODELS = ("muse-spark", "muse-image", "muse-video")


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _new_raw() -> str:
    return "sk-muse-" + secrets.token_urlsafe(24)


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def public_key(record: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in record.items() if k != "key_hash"}
    out["masked"] = f"{record.get('prefix', 'sk-muse')}…{record.get('last4', '')}"
    return out


class ApiKeyStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._keys: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._keys = {k: v for k, v in data.items() if isinstance(v, dict)}
        except Exception:  # noqa: BLE001
            self._keys = {}

    def _save(self) -> None:
        _atomic_write(self.path, self._keys)

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [public_key(dict(v)) for v in self._keys.values()]
        return sorted(rows, key=lambda x: x.get("created_at") or 0, reverse=True)

    def get(self, key_id: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._keys.get(key_id)
            return public_key(dict(value)) if value else None

    def has_any(self) -> bool:
        return bool(self._keys)

    def create(
        self,
        name: str,
        allowed_accounts: list[str] | None = None,
        models: list[str] | None = None,
        expires_at: int | None = None,
        rate_limit_per_day: int = 0,
    ) -> tuple[dict[str, Any], str]:
        raw = _new_raw()
        now = int(time.time())
        key_id = "key_" + secrets.token_hex(8)
        record = {
            "id": key_id,
            "name": name.strip()[:80] or "API key",
            "key_hash": _hash(raw),
            "prefix": raw[:12],
            "last4": raw[-4:],
            "created_at": now,
            "last_used_at": None,
            "use_count": 0,
            "usage_day": "",
            "usage_count_day": 0,
            "enabled": True,
            "allowed_accounts": list(allowed_accounts or []),
            "models": list(models or []),
            "expires_at": int(expires_at) if expires_at else None,
            "rate_limit_per_day": max(0, int(rate_limit_per_day or 0)),
        }
        with self._lock:
            self._keys[key_id] = record
            self._save()
        return public_key(dict(record)), raw

    def update(self, key_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            record = self._keys.get(key_id)
            if not record:
                return None
            for name in ("name", "enabled", "allowed_accounts", "models",
                         "expires_at", "rate_limit_per_day"):
                if name in fields and fields[name] is not None:
                    record[name] = fields[name]
            self._save()
            return public_key(dict(record))

    def rotate(self, key_id: str) -> tuple[dict[str, Any], str] | None:
        raw = _new_raw()
        with self._lock:
            record = self._keys.get(key_id)
            if not record:
                return None
            record["key_hash"] = _hash(raw)
            record["prefix"] = raw[:12]
            record["last4"] = raw[-4:]
            self._save()
            return public_key(dict(record)), raw

    def delete(self, key_id: str) -> bool:
        with self._lock:
            if key_id not in self._keys:
                return False
            del self._keys[key_id]
            self._save()
            return True

    def verify(self, raw: str) -> dict[str, Any] | None:
        if not raw:
            return None
        digest = _hash(raw)
        now = int(time.time())
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        with self._lock:
            record = next(
                (v for v in self._keys.values() if v.get("key_hash") == digest),
                None,
            )
            if not record or not record.get("enabled", True):
                return None
            expires = record.get("expires_at")
            if expires and int(expires) < now:
                return None
            if record.get("usage_day") != day:
                record["usage_day"] = day
                record["usage_count_day"] = 0
            record["usage_count_day"] = int(record.get("usage_count_day") or 0) + 1
            record["use_count"] = int(record.get("use_count") or 0) + 1
            record["last_used_at"] = now
            self._save()
            public = public_key(dict(record))
            limit = int(record.get("rate_limit_per_day") or 0)
            public["rate_limited"] = bool(limit and record["usage_count_day"] > limit)
            public["rate_limit_per_day"] = limit
            public["usage_count_day"] = record["usage_count_day"]
            return public
