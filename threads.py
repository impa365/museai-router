# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Mapeamento sessão do cliente → conta + thread do muse.ai.

O cliente manda um ID de sessão (header, campo ou fallback pelo primeiro
prompt). O router guarda a URL /thread/<uuid> para reutilizar o mesmo chat
do muse.ai nas próximas mensagens.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

THREAD_RE = re.compile(r"/thread/([0-9a-zA-Z-]+)")


def _hash(key_id: str, session_id: str) -> str:
    return hashlib.sha256(f"{key_id}:{session_id}".encode("utf-8")).hexdigest()


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


class ThreadStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        self._responses: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            if not self.path.exists():
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            threads = raw.get("threads")
            responses = raw.get("responses")
            cutoff = time.time() - 30 * 86400
            if isinstance(threads, dict):
                self._data = {
                    k: v for k, v in threads.items()
                    if isinstance(v, dict) and float(v.get("last_used_at") or 0) >= cutoff
                }
            if isinstance(responses, dict):
                self._responses = {
                    k: v for k, v in responses.items()
                    if isinstance(v, dict) and float(v.get("ts") or 0) >= cutoff
                }
        except Exception:  # noqa: BLE001
            self._data = {}
            self._responses = {}

    def _save(self) -> None:
        _atomic_write(self.path, {
            "version": 1,
            "threads": self._data,
            "responses": self._responses,
        })

    def get(self, key_id: str, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._data.get(_hash(key_id, session_id))
            return dict(value) if value else None

    def save(
        self,
        key_id: str,
        session_id: str,
        account_id: str,
        thread_url: str,
        user_count: int,
        first_user_hash: str,
        title: str = "",
    ) -> dict[str, Any]:
        match = THREAD_RE.search(thread_url or "")
        now = int(time.time())
        record = {
            "key_id": key_id,
            "account_id": account_id,
            "thread_url": thread_url,
            "thread_id": match.group(1) if match else "",
            "user_count": int(user_count),
            "first_user_hash": first_user_hash,
            "title": title[:160],
            "session_hint": session_id[:24],
            "created_at": now,
            "last_used_at": now,
        }
        with self._lock:
            existing = self._data.get(_hash(key_id, session_id)) or {}
            record["created_at"] = existing.get("created_at") or now
            self._data[_hash(key_id, session_id)] = record
            self._save()
            return dict(record)

    def remember_response(self, response_id: str, key_id: str, session_id: str) -> None:
        with self._lock:
            self._responses[response_id] = {
                "key_id": key_id,
                "session_id": session_id,
                "ts": int(time.time()),
            }
            self._save()

    def session_for_response(self, response_id: str, key_id: str) -> str | None:
        with self._lock:
            value = self._responses.get(response_id)
            if value and value.get("key_id") == key_id:
                return str(value.get("session_id") or "")
        return None

    def delete_for_account(self, account_id: str) -> int:
        with self._lock:
            before = len(self._data)
            self._data = {
                k: v for k, v in self._data.items()
                if v.get("account_id") != account_id
            }
            if len(self._data) != before:
                self._save()
            return before - len(self._data)

    def delete_for_key(self, key_id: str) -> int:
        with self._lock:
            before = len(self._data)
            self._data = {
                k: v for k, v in self._data.items()
                if v.get("key_id") != key_id
            }
            if len(self._data) != before:
                self._save()
            return before - len(self._data)

    def count(self) -> int:
        with self._lock:
            return len(self._data)
