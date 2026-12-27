#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Testes da fila de contas e do limite de vídeo (sem playwright, sem rede).

Uso: python tools/test_video_queue.py
"""
import os
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
os.environ["MUSE_ROUTER_MODE"] = "mock"

import app  # noqa: E402
from fastapi import HTTPException  # noqa: E402

CONTA = {"id": "acc_teste", "enabled": True, "ok": True,
         "last_used_at": 0, "created_at": 0}


def list_accounts():
    return [{"id": CONTA["id"]}]


def get_account(account_id):
    return dict(CONTA) if account_id == CONTA["id"] else None


def touch(acc):
    CONTA["last_used_at"] = time.time()


app.vault.list_accounts = list_accounts
app.vault.get_account = get_account
app.vault.touch = touch


def teste_fila():
    """Conta ocupada espera; se estourar, 429 (não 409)."""
    pool = app.AccountPool()
    assert pool.acquire(wait=1)["id"] == CONTA["id"]
    inicio = time.time()
    try:
        pool.acquire(wait=0.6)
        raise AssertionError("deveria levantar AccountsBusy")
    except app.AccountsBusy as exc:
        assert 0.5 < time.time() - inicio < 3
        assert exc.retry_after >= 5
    pool.release(CONTA["id"])
    assert pool.acquire(wait=1)["id"] == CONTA["id"]


def teste_erros():
    """409 só quando não há conta; conta ocupada é 429 com Retry-After."""
    app.vault.list_accounts = lambda: []
    try:
        app._acquire()
        raise AssertionError("deveria dar 409")
    except HTTPException as exc:
        assert exc.status_code == 409 and exc.detail == "no_muse_account_available"

    app.vault.list_accounts = list_accounts
    app.POOL.busy.add(CONTA["id"])
    try:
        app._acquire(wait=0.5)
        raise AssertionError("deveria dar 429")
    except HTTPException as exc:
        assert exc.status_code == 429 and exc.detail == "muse_accounts_busy"
        assert exc.headers and exc.headers.get("Retry-After")
    finally:
        app.POOL.release(CONTA["id"])


def teste_sessao_invalida():
    """Falha de sessão na única conta vira 401, não 409 genérico."""
    def falha(*_a, **_k):
        raise app.AccountAuthError(CONTA["id"], "sessão inválida")

    original = app._acquire
    app._acquire = falha
    try:
        app._run_with_failover(lambda acc: None, wait=0.1)
        raise AssertionError("deveria dar 401")
    except app.AccountAuthError as exc:
        assert "sessão inválida" in str(exc)
    finally:
        app._acquire = original


def teste_duracao():
    """Muse Video 2: 4–30s. Acima de 30s recusa com 400; abaixo de 4 cresce até 4."""
    assert app._video_duration(app.VideoRequest(duration=5)) == 5
    assert app._video_duration(app.VideoRequest(duration=30)) == 30
    assert app._video_duration(app.VideoRequest(duration=0)) == 6
    assert app._video_duration(app.VideoRequest(duration=2)) == 4
    assert app._video_duration(app.VideoRequest(seconds=12)) == 12
    for d in (31, 60, 90, 120):
        try:
            app._video_duration(app.VideoRequest(duration=d))
            raise AssertionError(f"{d}s deveria ser recusado")
        except HTTPException as exc:
            assert exc.status_code == 400 and "30s" in exc.detail


def teste_escopo_da_key():
    """Key apontando para conta reimportada explica o problema."""
    app.vault.list_accounts = list_accounts
    try:
        app._check_scope_accounts({"acc_antigo"})
        raise AssertionError("deveria recusar escopo antigo")
    except HTTPException as exc:
        assert exc.status_code == 409 and "scope_invalid" in exc.detail
    app._check_scope_accounts({CONTA["id"]})
    app._check_scope_accounts(None)


def teste_erro_da_tarefa():
    assert app._error_text(
        HTTPException(status_code=429, detail="muse_accounts_busy"),
    ) == "429 muse_accounts_busy"


if __name__ == "__main__":
    for teste in (teste_fila, teste_erros, teste_sessao_invalida,
                  teste_duracao, teste_escopo_da_key, teste_erro_da_tarefa):
        teste()
        print("ok", teste.__name__)
    print("todos os testes passaram")
