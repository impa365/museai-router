#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Testes offline das novidades 0.7 (Muse Image/Video 2, One-Tap, prompts e mock).

Sem rede, sem playwright, sem consumo de quota.
Uso: python tools/test_v070.py
"""
import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
os.environ["MUSE_ROUTER_MODE"] = "mock"

import app  # noqa: E402
import muse_client  # noqa: E402
import vault as vault_mod  # noqa: E402
from fastapi import HTTPException  # noqa: E402

PNG_1X1 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def teste_modelos():
    ids = [m["id"] for m in app.models()["data"]]
    assert {"muse-spark", "muse-image", "muse-video",
            "muse-image-2.0", "muse-video-2.0"} <= set(ids), ids


def teste_duracao_e_timeout():
    assert app._default_video_timeout(10) == 420
    assert app._default_video_timeout(16) == 600
    assert app._default_video_timeout(30) == 840


def teste_prompt_imagem():
    req = app.ImageRequest(
        prompt="Transforme em aquarela @Image1",
        images=[f"data:image/png;base64,{PNG_1X1}"],
    )
    prepared, kinds = app._prepare_references(app._reference_list(req))
    assert kinds == ["image"] and prepared[0].startswith("data:image/png;base64,")
    prompt = app._build_image_prompt(req, kinds)
    assert "@Image1" in prompt and "Entrega direta" in prompt
    vazio = app._build_image_prompt(app.ImageRequest(prompt="um cubo"), [])
    assert "totalmente nova" in vazio


def teste_prompt_video():
    for ratio in ("21:9", "16:9", "9:16", "4:3", "1:1", "3:4"):
        req = app.VideoRequest(prompt="uma bicicleta", duration=12, aspect_ratio=ratio)
        prompt = app._build_video_prompt(req, [])
        assert "duração exatamente 12 segundos" in prompt
        assert "canal interno" in prompt and "Execução direta" in prompt
        assert ratio in prompt, (ratio, prompt)
    # dimensões WxH -> razão mais próxima
    req = app.VideoRequest(prompt="x", duration=30, size="1280x720")
    assert "16:9" in app._build_video_prompt(req, [])
    assert app._video_ratio("1920x1080", None) == "16:9"
    assert app._video_ratio(None, "1080x1920") == "9:16"


def teste_video_referencias_e_modo():
    req = app.VideoRequest(
        prompt="Edite o vídeo @Video1",
        duration=8,
        video_mode="edit",
        videos=["data:video/mp4;base64,AAAA"],
        images=[f"data:image/png;base64,{PNG_1X1}"],
    )
    refs = app._reference_list(req)
    # vídeos vêm depois de images no request; o helper videos_first põe vídeo antes
    prepared, kinds = app._prepare_references(refs)
    assert kinds == ["image", "video"], kinds
    prepared, kinds = app._videos_first(prepared, kinds)
    assert kinds == ["video", "image"]
    prompt = app._build_video_prompt(req, kinds)
    assert "edição de vídeo" in prompt and "do not continue it" in prompt
    assert "@Video1" in prompt and "@Image1" in prompt
    extend = app._build_video_prompt(
        app.VideoRequest(prompt="continue", duration=6, video_mode="extend"),
        ["video"],
    )
    assert "continuação de vídeo" in extend.lower()


def teste_chines_segmentacao():
    req = app.VideoRequest(
        prompt='[镜头1] 旁白用中文说：“今天天气真好，我们一起去公园散步吧。”',
        duration=30,
    )
    prompt = app._build_video_prompt(req, [])
    assert "chinês" in prompt and "10–15s" in prompt
    curto = app._build_video_prompt(
        app.VideoRequest(prompt=req.prompt, duration=15), [],
    )
    assert "chinês" not in curto


def teste_referencias_chat():
    msg = app.ChatMessage(role="user", content=[
        {"type": "text", "text": "o que tem na imagem?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
    ])
    refs = app._latest_user_image_refs([msg])
    assert refs == ["data:image/png;base64,abc"], refs
    # Anthropic image block base64
    anth = [{"role": "user", "content": [
        {"type": "text", "text": "veja"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "abc"}},
    ]}]
    assert app._anthropic_user_image_refs(anth) == ["data:image/png;base64,abc"]


def teste_one_tap_helpers():
    agora = 1_800_000_000
    cookies = {
        "hatch_sess": "s", "hatch_vml": "v",
        "__Host-hatch_one_tap": "ot", "hatch_native_auth_device": "dev",
        "hatch_native_auth_csrf": "lixo",
    }
    exps = {
        "hatch_sess": agora + 20 * 86400,
        "hatch_vml": agora + 2 * 86400,
        "__Host-hatch_one_tap": agora + 60 * 86400,
        "hatch_native_auth_device": agora + 20 * 86400,
    }
    ck, ce = muse_client._clean_auth_cookies(cookies, exps)
    assert "hatch_native_auth_csrf" not in ck and "hatch_native_auth_csrf" not in ce
    # fora da janela ainda
    assert not muse_client._needs_one_tap_renewal(ck, ce, now=agora)
    # hatch_sess com menos de 15 dias entra na janela
    ce["hatch_sess"] = agora + 10 * 86400
    assert muse_client._needs_one_tap_renewal(ck, ce, now=agora)
    # one_tap faltando nunca tenta
    ck2 = dict(ck); ck2.pop("__Host-hatch_one_tap")
    assert not muse_client._needs_one_tap_renewal(ck2, ce, now=agora)


def teste_expiry_cofre():
    cookies = [
        {"name": "hatch_vml", "expirationDate": 1000},
        {"name": "hatch_sess", "expirationDate": 500},
        {"name": "dpr", "expirationDate": 100},
    ]
    assert vault_mod.CookieVault._expiry(cookies) == 500.0
    cookies = [
        {"name": "hatch_vml", "expirationDate": 1000},
        {"name": "hatch_sess", "expirationDate": 5000},
    ]
    assert vault_mod.CookieVault._expiry(cookies) == 1000.0


def teste_mock_client():
    acc = {"id": "acc_x", "label": "mock"}
    mock = muse_client.MockClient()
    res = mock.complete(acc, "oi", thread_url=None, references=[])
    assert "mock" in res["text"] and "/thread/" in res["thread_url"]
    chunks = list(mock.stream(acc, "oi", thread_url=None, references=[]))
    assert chunks and "mock" in chunks[0]
    img = mock.generate(acc, "gato", expect="image")
    assert Path(img["path"]).is_file() and img["kind"] == "image"
    vid = mock.generate(acc, "gato", expect="video")
    assert Path(vid["path"]).is_file() and vid["kind"] == "video"
    Path(img["path"]).unlink(missing_ok=True)
    Path(vid["path"]).unlink(missing_ok=True)


def teste_renew_session_one_tap_mock():
    """Simula /api/session 401 -> One-Tap -> /api/session 200 assigned."""
    import types
    from unittest.mock import patch

    now = int(time.time())
    calls = {"restart": 0, "login": 0, "session": 0}

    class Resp:
        def __init__(self, status_code=200, payload=None, cookies=None):
            self.status_code = status_code
            self._payload = payload
            self.cookies = cookies or []
            self.raw = None
            self.text = json.dumps(payload or {})

        def json(self):
            if self._payload is None:
                raise ValueError("no json")
            return self._payload

    class Cookie:
        def __init__(self, name, value, expires):
            self.name = name
            self.value = value
            self.expires = expires

    session_calls = {"n": 0}

    def fake_get(url, **kwargs):
        if url.endswith("/api/session"):
            session_calls["n"] += 1
            calls["session"] += 1
            if session_calls["n"] == 1:
                return Resp(401, {"error": "Authentication required"})
            return Resp(200, {"status": "assigned", "vm_id": "vm1", "vm_state": "RUNNING"})
        raise AssertionError(url)

    def fake_post(url, **kwargs):
        if url.endswith("/api/auth/native/restart"):
            calls["restart"] += 1
            return Resp(201, {
                "csrf_token": "csrf",
                "saved_accounts": [{
                    "saved_account_id": "pfbid_x", "one_tap_available": True,
                    "display_label": "conta",
                }],
            })
        if url.endswith("/api/auth/native/one-tap-login"):
            calls["login"] += 1
            return Resp(200, {"redirect_to": "/"}, [
                Cookie("hatch_sess", "novo_sess", now + 30 * 86400),
                Cookie("__Host-hatch_one_tap", "novo_ot", now + 90 * 86400),
            ])
        raise AssertionError(url)

    fake_requests = types.ModuleType("requests")
    fake_requests.RequestException = Exception
    fake_requests.get = fake_get
    fake_requests.post = fake_post

    sealed = {
        "user_agent": "UA",
        "cookies": [
            {"name": "hatch_sess", "value": "velho_sess",
             "expirationDate": now + 25 * 86400},
            {"name": "__Host-hatch_one_tap", "value": "velho_ot",
             "expirationDate": now + 80 * 86400},
            {"name": "hatch_native_auth_device", "value": "dev",
             "expirationDate": now + 25 * 86400},
            {"name": "hatch_vml", "value": "velho_vml",
             "expirationDate": now + 3600},
        ],
    }
    with patch.dict(sys.modules, {"requests": fake_requests}):
        res = muse_client.renew_session(sealed, wake_vm=False, timeout=5)
    assert res["ok"] and res["status"] == "assigned", res
    assert res["one_tap_renewed"] is True and res["changed"] is True, res
    assert calls["restart"] == 1 and calls["login"] == 1, calls
    assert calls["session"] == 2, calls
    assert res["cookies"]["hatch_sess"] == "novo_sess"
    assert res["cookies"]["__Host-hatch_one_tap"] == "novo_ot"
    assert res["cookies_exp"]["hatch_sess"] >= now + 29 * 86400


def teste_classificacao_midia():
    assert muse_client._media_quota_exhausted(
        "video_daily_budget_exhausted — Your video limit for the last 7 days has been reached."
    )
    assert muse_client._media_quota_exhausted(
        "Você atingiu o limite diário de vídeos. Tente novamente amanhã."
    )
    assert not muse_client._media_quota_exhausted("O limite semanal reinicia amanhã.")
    assert muse_client._media_progress_pending(
        "Vou gerar o vídeo agora e te envio assim que ficar pronto."
    )
    assert muse_client._media_completion_claim("Prontinho, o vídeo já está aqui!")
    assert not muse_client._media_completion_claim(
        "Vou gerar o vídeo; assim que ficar pronto eu envio."
    )
    assert muse_client._media_service_busy("O serviço de vídeo está temporariamente indisponível (503).")
    assert not muse_client._media_service_busy(
        "O vídeo não está disponível na sua região (country/region)."
    )


if __name__ == "__main__":
    for fn in (
        teste_modelos, teste_duracao_e_timeout, teste_prompt_imagem,
        teste_prompt_video, teste_video_referencias_e_modo,
        teste_chines_segmentacao, teste_referencias_chat,
        teste_one_tap_helpers, teste_expiry_cofre, teste_mock_client,
        teste_renew_session_one_tap_mock, teste_classificacao_midia,
    ):
        fn()
        print("ok", fn.__name__)
    print("todos os testes 0.7 passaram")
