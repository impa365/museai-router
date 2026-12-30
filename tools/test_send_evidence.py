#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Testes da confirmação de envio do Playwright (contribuição PR #2).

Cobre a evidência literal, normalizada e estrutural para prompts longos,
o diagnóstico sem vazamento de texto e o recorte da linha de base do agente.

Uso: python tools/test_send_evidence.py
"""
from __future__ import annotations

import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

import muse_client as M  # noqa: E402


def main() -> None:
    prompt = "Crie um relatório com os dados do projeto e explique cada etapa."
    base = {
        "composer_found": True, "composer_empty": True, "composer_len": 0,
        "users": 2, "cnt": 1, "txt": "resposta anterior", "stop": False,
    }

    # composer ainda preenchido nunca confirma
    data = dict(base, composer_empty=False, composer_len=20, users=3,
                last_user_txt=M._norm_text(prompt)[:40])
    assert M.send_evidence(prompt, data, base, 2) is None

    # literal: nova bolha do usuário contém o começo do prompt e composer esvaziou
    data = dict(base, users=3, last_user_txt="Olá " + M._norm_text(prompt)[:40] + " ...")
    assert M.send_evidence(prompt, data, base, 2) == "literal"

    # normalizado: mesma frase com outra caixa/pontuação
    prompt2 = "Crie um aplicativo com autenticação e banco de dados"
    base2 = dict(base, users=1)
    data2 = dict(base, users=2,
                 last_user_txt="crie um aplicativo com autenticação e banco de dados!")
    assert M.send_evidence(prompt2, data2, base2, 1) == "normalizado"

    # prompt longo: bolha do usuário truncada/diferente ainda confirma
    long_prompt = ("Regras e ferramentas do agente externo. " * 8).strip()
    assert len(long_prompt) >= M._LONG_PROMPT_CHARS
    base3 = dict(base, users=2)
    data3 = dict(base, users=3, last_user_txt="[mensagem longa recolhida]")
    assert M.send_evidence(long_prompt, data3, base3, 2) == "estrutural-usuario"

    # prompt longo: agente começou a responder sem nova bolha de usuário
    base4 = dict(base, users=2, cnt=1, txt="antes", stop=False)
    data4 = dict(base, users=2, cnt=2, txt="depois", stop=True)
    assert M.send_evidence(long_prompt, data4, base4, 2) == "estrutural-agente"

    # prompt curto não usa evidência estrutural
    assert M.send_evidence("pedido curto", data4, base4, 2) is None

    # composer não encontrado nunca confirma
    data5 = dict(base4, composer_found=False, composer_empty=True, users=3, cnt=2)
    assert M.send_evidence(long_prompt, data5, base4, 2) is None

    # diagnóstico não contém texto do usuário/agente
    diag = M.send_diag(
        dict(base, last_user_txt="SEGREDO-DO-USUARIO", txt="SEGREDO-DA-RESPOSTA",
             users=3, cnt=2, composer_len=12),
        base,
    )
    assert "SEGREDO" not in diag
    assert "users=3/2" in diag and "agents=2/1" in diag and "composer_len=12" in diag

    # recorte da linha de base quando a bolha do usuário não apareceu
    assert M._strip_agent_baseline("resposta antiga\nnova resposta", "resposta antiga") == "nova resposta"
    assert M._strip_agent_baseline("resposta antiga", "resposta antiga") == ""
    assert M._strip_agent_baseline("nova", "antiga") == "nova"
    assert M._strip_agent_baseline("qualquer", "") == "qualquer"

    print("ok confirmacao de envio (PR #2)")


if __name__ == "__main__":
    main()
