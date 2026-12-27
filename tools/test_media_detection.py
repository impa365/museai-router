#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Testa o detector de mídia em um DOM de mentira (sem musa.ai, sem rede).

Cobre os casos que já causaram vídeo não encontrado: <video> com <source>,
<video> só com poster, capa clicável, link direto e player em diálogo.

Uso: python tools/test_media_detection.py
"""
import json
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

import muse_client  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

HTML = """<!doctype html><html><body><main>
<div data-testid="hatch-chat-attachment-presentation-video" id="a1">
  <video src="https://cdn.example/a.mp4"></video>
</div>
<div data-testid="hatch-chat-attachment-presentation-video" id="a2">
  <video><source src="https://cdn.example/b.mp4"></video>
</div>
<div data-testid="hatch-chat-attachment-presentation-video" id="a3">
  <video poster="https://cdn.example/c.jpg"></video>
  <img src="https://cdn.example/c.jpg">
</div>
<div data-testid="hatch-chat-attachment-presentation-image" id="a4">
  <img src="https://cdn.example/d.png">
</div>
<div data-testid="hatch-chat-attachment-presentation-video" id="a5">
  <video src="blob:https://muse.ai/abc"></video>
</div>
<div class="hatch-agent-bubble-bg" id="b1">
  <a href="https://cdn.example/e.mp4" download>Baixar vídeo</a>
</div>
</main>
<div data-testid="hatch-chat-attachment-presentation-video" id="player">
  <button id="abrir"><img src="https://cdn.example/cover.jpg" width="320" height="180"></button>
</div>
<div data-testid="hatch-chat-attachment-presentation-video" id="lazy">
  <div data-hatch-video-wrapper data-hatch-video-ready="false">
    <img src="https://cdn.example/lazy-poster.jpg" width="320" height="180">
  </div>
</div>
<div data-testid="hatch-chat-attachment-presentation-file" id="doc">
  <img src="https://cdn.example/file-icon.png">
</div>
<div role="dialog" id="viewer" hidden>
  <video src="https://cdn.example/final.mp4" width="720" height="1280"></video>
  <a href="https://cdn.example/final.mp4" download>Baixar</a>
  <button aria-label="Download video">Download</button>
</div>
<aside class="hatch-status-panel-sliding-surface">
  <video src="https://cdn.example/avatar.mp4" data-hatch-media-owner="avatar-layer"></video>
</aside>
<script>
  document.getElementById('abrir').addEventListener('click', () => {
    document.getElementById('viewer').hidden = false;
  });
</script>
</body></html>"""


def main() -> None:
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_content(HTML)
        atts = json.loads(page.evaluate(muse_client._ATT_JS))
        diag = json.loads(page.evaluate(muse_client._DIAG_JS))
        aberto = page.evaluate(muse_client._OPEN_VIDEO_JS, {
            "tid": "hatch-chat-attachment-presentation-video", "src": "",
        })
        viewer = json.loads(page.evaluate(muse_client._VIEWER_MEDIA_JS))
        lazy = next(a for a in atts if a["src"].endswith("lazy-poster.jpg"))
        assert lazy["videoWrapper"] is True and lazy["videoReady"] == "false", lazy
        assert not any("file-icon.png" in a["src"] for a in atts), atts
        browser.close()

    assert any(a["vSrc"].endswith("a.mp4") for a in atts), atts
    assert any(a["vSrc"].endswith("b.mp4") for a in atts), atts
    assert any(a["kind"] == "preview" and a["poster"].endswith("c.jpg")
               for a in atts), atts
    assert any(a["src"].endswith("d.png") and not a["hasVideo"] for a in atts), atts
    assert any(a["vSrc"].startswith("blob:") for a in atts), atts
    assert any(any(l["href"].endswith("e.mp4") for l in a["links"])
               for a in atts), atts
    assert diag["videos"] and diag["imagens"] and diag["links"], diag
    assert aberto == "clicked", aberto
    assert any(v["src"].endswith("final.mp4") for v in viewer["videos"]), viewer
    assert not any("avatar" in v["src"] for v in viewer["videos"]), viewer
    assert any(l["href"].endswith("final.mp4") for l in viewer["links"]), viewer

    # Viewer de imagem só considera imagem nova dentro do diálogo, ignorando a
    # referência do usuário (fora do diálogo) e o thumbnail do chat.
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_content("""
        <div class="group/msg"><img id="ref" src="https://cdn.example/ref-1024.png" style="width:1024px;height:1024px"></div>
        <div data-testid="hatch-chat-attachment-presentation-image">
          <img src="https://cdn.example/thumb-498.png">
        </div>
        <div role="dialog"><img src="https://cdn.example/full-1600.png" style="width:1600px;height:1600px"></div>""")
        page.evaluate("() => { document.querySelectorAll('img').forEach(i => { i.complete; Object.defineProperty(i, 'complete', {value:true}); Object.defineProperty(i, 'naturalWidth', {value: i.src.includes('ref') ? 1024 : (i.src.includes('full') ? 1600 : 498)}); Object.defineProperty(i, 'naturalHeight', {value: i.src.includes('ref') ? 1024 : (i.src.includes('full') ? 1600 : 498)}); }); }")
        best = page.evaluate(muse_client._VIEWER_IMG_JS, {
            "src": "https://cdn.example/thumb-498.png",
            "minW": 498,
            "stale": ["https://cdn.example/ref-1024.png"],
        })
        browser.close()
    best = json.loads(best) if best else None
    assert best and best["src"].endswith("full-1600.png"), best

    # Escopo: o vídeo de boas-vindas (antes da mensagem do usuário) não pode
    # ser confundido com o resultado da geração.
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_content("""
        <div class="hatch-chat-groupable-bubble hatch-agent-bubble-bg" id="intro">
          <video src="https://cdn.example/mascote.mp4"></video>
        </div>
        <div class="hatch-chat-groupable-bubble chat-user-bubble" id="user">crie o vídeo</div>
        <div class="hatch-chat-groupable-bubble hatch-agent-bubble-bg" id="resp">
          <video src="https://cdn.example/resultado.mp4"></video>
        </div>
        <aside class="hatch-status-panel-sliding-surface">
          <video src="https://cdn.example/avatar.mp4" data-hatch-media-owner="avatar-layer"></video>
        </aside>""")
        escopo = json.loads(page.evaluate(muse_client._ATT_JS))
        browser.close()
    fontes = [a["vSrc"] for a in escopo]
    assert not any("mascote" in s for s in fontes), escopo
    assert not any("avatar" in s for s in fontes), escopo
    assert any("resultado" in s for s in fontes), escopo
    print("ok: detector de vídeo (src, source, poster, capa, blob, link, player e escopo)")


if __name__ == "__main__":
    main()
