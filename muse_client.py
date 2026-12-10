# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Clientes do muse.ai.

MockClient: responde localmente para testar a API sem navegador.
PlaywrightClient: mantém um Chromium headless com uma página "quente" por conta,
envia a mensagem pelo botão real do composer e captura a resposta pelo DOM.

A renovação de sessão (`renew_session`) é feita por HTTP puro em /api/session,
sem navegador — é o mesmo mecanismo que o site usa para renovar o hatch_vml.
"""
from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from pathlib import Path
from typing import Any

try:  # Usa o armazenamento de certificados do Windows (proxy corporativo).
    import truststore

    truststore.inject_into_ssl()
except Exception:  # pragma: no cover - opcional
    pass

DATA = Path(__file__).resolve().parent / "data"
DATA.mkdir(parents=True, exist_ok=True)

SITE = "https://muse.ai"
THREAD_URL = SITE + "/thread/new"
UA_DEFAULT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)


class MuseAuthError(RuntimeError):
    """Sessão inválida/expirada: precisa reimportar cookies."""


class MuseSessionUnavailable(RuntimeError):
    """/api/session respondeu, mas a conta não tem workspace atribuído."""


def _same_site(value: str | None) -> str:
    v = (value or "").lower()
    if v == "strict":
        return "Strict"
    if v == "none":
        return "None"
    return "Lax"


def storage_state_from(sealed: dict[str, Any]) -> dict[str, Any]:
    cookies = []
    for c in sealed.get("cookies") or []:
        cookies.append({
            "name": c.get("name"),
            "value": c.get("value"),
            "domain": c.get("domain") or ".muse.ai",
            "path": c.get("path") or "/",
            "expires": float(c["expirationDate"]) if c.get("expirationDate") else -1,
            "httpOnly": bool(c.get("httpOnly")),
            "secure": bool(c.get("secure")),
            "sameSite": _same_site(c.get("sameSite")),
        })
    return {"cookies": cookies, "origins": []}


def _cookie_map(sealed: dict[str, Any]) -> dict[str, str]:
    return {
        c["name"]: c["value"]
        for c in sealed.get("cookies") or []
        if c.get("name") and c.get("value")
    }


def _harvest(response, cookies: dict[str, str], expires: dict[str, int]) -> bool:
    changed = False
    for c in response.cookies:
        if not c.value:
            continue
        if cookies.get(c.name) != c.value:
            changed = True
        cookies[c.name] = c.value
        if c.expires:
            expires[c.name] = int(float(c.expires))
    return changed


def _proxy_options(proxy: Any) -> dict[str, Any] | None:
    """Converte string/dict de proxy no formato do Playwright."""
    if not proxy:
        return None
    from urllib.parse import unquote, urlsplit

    if isinstance(proxy, str):
        u = urlsplit(proxy)
        if not u.hostname:
            return None
        server = f"{u.scheme or 'http'}://{u.hostname}"
        if u.port:
            server += f":{u.port}"
        opts: dict[str, Any] = {"server": server}
        if u.username:
            opts["username"] = unquote(u.username)
        if u.password:
            opts["password"] = unquote(u.password)
        return opts
    if isinstance(proxy, dict):
        server = str(proxy.get("server") or "")
        if not server:
            return None
        opts = {"server": server}
        if proxy.get("username"):
            opts["username"] = str(proxy["username"])
        if proxy.get("password"):
            opts["password"] = str(proxy["password"])
        return opts
    return None


def _requests_proxies(proxy: Any) -> dict[str, str] | None:
    if not proxy:
        return None
    from urllib.parse import quote, urlsplit, urlunsplit

    if isinstance(proxy, dict):
        server = str(proxy.get("server") or "")
        if not server:
            return None
        u = urlsplit(server)
        netloc = u.hostname or ""
        if u.port:
            netloc += f":{u.port}"
        user = proxy.get("username") or ""
        pwd = proxy.get("password") or ""
        if user:
            netloc = f"{quote(str(user))}:{quote(str(pwd))}@{netloc}"
        proxy = urlunsplit((u.scheme or "http", netloc, "", "", ""))
    return {"http": str(proxy), "https": str(proxy)}


def renew_session(
    sealed: dict[str, Any],
    wake_vm: bool = True,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Renova hatch_vml/hatch_sess via /api/session e opcionalmente acorda a VM.

    Não abre navegador. Devolve os cookies rotacionados para o cofre persistir.
    """
    import requests

    cookies = _cookie_map(sealed)
    expires: dict[str, int] = {}
    for c in sealed.get("cookies") or []:
        if c.get("name") and c.get("expirationDate"):
            try:
                expires[c["name"]] = int(float(c["expirationDate"]))
            except (TypeError, ValueError):
                pass

    proxies = _requests_proxies(sealed.get("proxy"))
    headers = {
        "User-Agent": sealed.get("user_agent") or UA_DEFAULT,
        "Origin": SITE,
        "Referer": THREAD_URL,
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items() if v),
    }

    try:
        r = requests.get(
            SITE + "/api/session", headers=headers,
            timeout=timeout, allow_redirects=False, proxies=proxies,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"/api/session falhou ({type(exc).__name__})") from None

    if r.status_code == 401:
        raise MuseAuthError("sessão inválida (HTTP 401); reimporte os cookies")
    if r.status_code != 200:
        raise RuntimeError(f"/api/session HTTP {r.status_code}")

    changed = _harvest(r, cookies, expires)
    try:
        sj = r.json()
    except ValueError:
        raise RuntimeError("/api/session retornou resposta não-JSON") from None

    status = sj.get("status")
    vm_id = sj.get("vm_id")
    vm_state = sj.get("vm_state")
    wake_requested = False

    if status != "assigned":
        return {
            "ok": False,
            "status": status,
            "vm_id": vm_id,
            "vm_state": vm_state,
            "cookies": cookies,
            "cookies_exp": expires,
            "changed": changed,
        }

    if wake_vm and vm_id and vm_state != "DISABLED":
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
        try:
            rw = requests.post(
                SITE + "/api/hatch/vm/wake",
                headers=headers,
                json={
                    "vm_id": vm_id,
                    "retry_count": 0,
                    "connect_attempt_id": hashlib.sha1(
                        f"{time.time()}-{vm_id}".encode()
                    ).hexdigest(),
                },
                timeout=min(timeout, 10),
                allow_redirects=False,
                proxies=proxies,
            )
            wake_requested = rw.status_code == 200
            changed = _harvest(rw, cookies, expires) or changed
        except requests.RequestException:
            pass

    return {
        "ok": status == "assigned",
        "status": status,
        "vm_id": vm_id,
        "vm_state": vm_state,
        "wake_requested": wake_requested,
        "cookies": cookies,
        "cookies_exp": expires,
        "changed": changed,
    }


# --------------------------------------------------------------------------
# Referências (imagem/vídeo) e resultados de mídia
# --------------------------------------------------------------------------
MAX_REFS = 10
MAX_REF_BYTES = 40 * 1024 * 1024
MAX_REF_TOTAL = 100 * 1024 * 1024
UPLOAD_DIR = DATA / "uploads"
MEDIA_DIR = DATA / "media"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

MIME_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg",
    "image/gif": ".gif", "image/webp": ".webp", "image/avif": ".avif",
    "image/heic": ".heic", "image/heif": ".heif",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/3gpp": ".3gp",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/msword": ".doc",
    "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/mp4": ".m4a", "audio/ogg": ".ogg", "audio/flac": ".flac",
    "audio/aac": ".aac", "audio/opus": ".opus",
}


def _sniff_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"mif1"):
            return "image/heic"
        if brand in (b"M4A ", b"M4B ", b"M4P "):
            return "audio/mp4"
        if brand in (b"qt  ",):
            return "video/quicktime"
        return "video/mp4"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    if data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3"):
        return "audio/mpeg"
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"PK\x03\x04"):
        return "application/zip"
    return ""


def normalize_reference(value: Any) -> tuple[bytes, str]:
    """Aceita URL http(s), data URL ou base64 puro e devolve (bytes, mime)."""
    import base64
    import binascii

    if not value:
        raise ValueError("referência vazia")
    text = str(value).strip()

    if text.startswith("data:"):
        head, sep, payload = text.partition(",")
        if not sep:
            raise ValueError("data URL inválida")
        mime = head[5:].split(";", 1)[0].lower()
        try:
            data = base64.b64decode(payload, validate=True) if ";base64" in head.lower() else payload.encode()
        except (binascii.Error, ValueError) as exc:
            raise ValueError("data URL com base64 inválido") from exc
        return data, mime or _sniff_mime(data)

    if text.startswith(("http://", "https://")):
        import requests

        try:
            with requests.get(text, stream=True, timeout=30) as r:
                if r.status_code != 200:
                    raise ValueError(f"download HTTP {r.status_code}")
                mime = (r.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                chunks, total = [], 0
                for chunk in r.iter_content(1 << 20):
                    total += len(chunk)
                    if total > MAX_REF_BYTES:
                        raise ValueError("referência maior que 40 MiB")
                    chunks.append(chunk)
            data = b"".join(chunks)
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"download falhou ({type(exc).__name__})") from None
        return data, mime or _sniff_mime(data)

    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("referência deve ser URL, data URL ou base64") from None
    return data, _sniff_mime(data)


_ATT_JS = r"""() => {
  const list = []; const seen = new Set();
  const addEl = (el, tid) => {
    if (!el || seen.has(el)) return;
    seen.add(el);
    if (el.closest('form, [class*=chat-user-bubble], [class*="group/msg"]')) return;
    const v = el.querySelector('video') || (el.tagName === 'VIDEO' ? el : null);
    const img = el.querySelector('img') || (el.tagName === 'IMG' ? el : null);
    const isVid = (tid || '').includes('video') || !!v;
    const primary = isVid ? (v || img) : (img || v);
    const src = primary ? (primary.currentSrc || primary.src || '') : '';
    if (src && !seen.has(src)) {
      seen.add(src);
      list.push({
        tid: tid || el.getAttribute('data-testid') || (isVid ? 'video' : 'image'),
        hasVideo: !!v, hasImg: !!img, src,
        vSrc: v ? (v.currentSrc || v.src || '') : '',
        iSrc: img ? (img.currentSrc || img.src || '') : '',
        w: primary ? (primary.videoWidth || primary.naturalWidth || 0) : 0,
        h: primary ? (primary.videoHeight || primary.naturalHeight || 0) : 0,
      });
    }
  };
  document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]')
    .forEach((a) => addEl(a, a.getAttribute('data-testid')));
  document.querySelectorAll('div[class*="hatch-agent-bubble-bg"] img, div[class*="hatch-agent-bubble-bg"] video')
    .forEach((m) => {
      const s = m.currentSrc || m.src || '';
      if (s && !s.includes('avatar') && !s.includes('emoji')) addEl(m.parentElement || m, 'agent-media');
    });
  return JSON.stringify(list);
}"""

_ATTACHED_COUNT_JS = r"""() => {
  const ta = document.querySelector('textarea');
  if (!ta) return 0;
  const rx = /remove\s*attachment|remover\s*anexo|excluir\s*anexo/i;
  let el = ta.parentElement;
  for (let i = 0; i < 6 && el && el !== document.body; i++) {
    const n = [...el.querySelectorAll('button[aria-label]')]
      .filter((b) => rx.test(b.getAttribute('aria-label') || '')).length;
    if (n) return n;
    el = el.parentElement;
  }
  return 0;
}"""

_CLEAR_ATTACHMENTS_JS = r"""() => {
  const rx = /remove\s*attachment|remover\s*anexo|excluir\s*anexo/i;
  const btns = [...document.querySelectorAll('button[aria-label]')]
    .filter((b) => rx.test(b.getAttribute('aria-label') || ''));
  btns.forEach((b) => b.click());
  return btns.length;
}"""

_EXTRACT_JS = r"""(async (src) => {
  try {
    const r = await fetch(src);
    if (!r.ok) return JSON.stringify({ ok: false, err: 'http-' + r.status });
    const b = await r.blob();
    const ab = await b.arrayBuffer();
    const bytes = new Uint8Array(ab);
    let s = '';
    for (let i = 0; i < bytes.length; i += 65536) {
      s += String.fromCharCode.apply(null, bytes.subarray(i, i + 65536));
    }
    return JSON.stringify({ ok: true, mime: b.type || '', size: b.size, url: src, b64: btoa(s) });
  } catch (e) {
    return JSON.stringify({ ok: false, err: String(e) });
  }
})"""

_OPEN_VIEWER_JS = r"""(src) => {
  const img = [...document.querySelectorAll('img')].find((m) => (m.currentSrc || m.src || '') === src);
  if (!img) return 'no-thumbnail';
  const box = img.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
  const b = img.closest('button,[role=button]');
  if (!b || !box || !box.contains(b)) return 'no-button';
  if (b.disabled || b.getAttribute('aria-disabled') === 'true') return 'disabled';
  b.click();
  return 'clicked';
}"""

_VIEWER_IMG_JS = r"""(arg) => {
  const src = arg.src, minW = arg.minW;
  let best = null;
  document.querySelectorAll('img').forEach((m) => {
    const s = m.currentSrc || m.src || '';
    if (!s || s === src || !m.complete || !(m.naturalWidth > minW)) return;
    if (m.closest('[data-testid^="hatch-chat-attachment-presentation-"]')) return;
    const area = m.naturalWidth * m.naturalHeight;
    if (!best || area > best.area) {
      best = { src: s, w: m.naturalWidth, h: m.naturalHeight, area };
    }
  });
  return JSON.stringify(best);
}"""

_CLOSE_VIEWER_JS = r"""() => {
  const t = document.activeElement || document.body;
  ['keydown', 'keyup'].forEach((k) => t.dispatchEvent(new KeyboardEvent(k, {
    key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true, cancelable: true,
  })));
  return 1;
}"""

_REFUSAL_PATTERNS = (
    "não consegui gerar", "nao consegui gerar", "não foi possível gerar",
    "nao foi possivel gerar", "não posso gerar", "nao posso gerar",
    "não consigo gerar", "nao consigo gerar", "não posso criar imagens",
    "i can't generate", "i cannot generate", "unable to generate",
    "couldn't generate", "could not generate",
)


_QUOTA_OPEN_JS = r"""() => {
  const b = [...document.querySelectorAll('[data-testid="hatch-dock-more"]')]
    .find((e) => e.getClientRects().length > 0);
  if (!b) return false;
  b.click();
  return true;
}"""

_QUOTA_MENU_JS = r"""() => {
  const visible = (e) => e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden';
  const isSettings = (e) => (e.textContent || '').trim().startsWith('Settings');
  const cands = [...document.querySelectorAll('[role=menuitem]')].filter(visible);
  const b = cands.find((e) => isSettings(e)
    || [...e.querySelectorAll('span,div')].some((x) =>
      (x.textContent || '').trim() === 'Settings'));
  if (!b) return false;
  b.click();
  return true;
}"""

_QUOTA_DIALOG_JS = r"""() => {
  const d = [...document.querySelectorAll('[role=dialog],[aria-modal=true]')]
    .find((e) => e.getClientRects().length > 0
      && getComputedStyle(e).visibility !== 'hidden');
  return d ? (d.innerText || '') : '';
}"""


def parse_quota(txt: str) -> dict[str, Any]:
    import re
    import unicodedata

    normalized = unicodedata.normalize("NFKC", txt or "")
    lines = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
    start = next(
        (i + 1 for i, ln in enumerate(lines)
         if ln.lower() in ("usage", "用量", "使用量")),
        0,
    )
    lines = lines[start:]
    end = next(
        (i for i, ln in enumerate(lines)
         if ln.lower() in ("language", "语言", "語言")),
        len(lines),
    )
    lines = lines[:end]
    out: dict[str, Any] = {"found": False, "raw": "\n".join(lines[:40])}

    for ln in lines:
        if re.fullmatch(r".{1,60}?(?:\s+plan|計劃|计划|方案)", ln, re.I):
            out["plan"] = ln
            break
    text = "\n".join(lines)
    reset = re.search(r"Weekly limit resets? on ([^\n]+)", text, re.I)
    if reset:
        out["weekly_reset"] = reset.group(1).strip()
    used = re.search(r"(\d+)%\s*used", text, re.I)
    if used:
        out["weekly_used_pct"] = int(used.group(1))
    extra_at = next(
        (i for i, ln in enumerate(lines)
         if re.match(r"^(?:Additional|Extra)\s+tokens", ln, re.I)),
        None,
    )
    if extra_at is not None:
        block = "\n".join(lines[extra_at:extra_at + 4])
        extra = re.search(r"(\d+)%\s*used(?:\s*\(([^)]*)\))?", block, re.I)
        if extra:
            out["extra_used_pct"] = int(extra.group(1))
            if extra.group(2):
                out["extra_left"] = extra.group(2).strip()
    out["found"] = "weekly_used_pct" in out or "plan" in out
    return out


class MockClient:
    mode = "mock"

    def __init__(self) -> None:
        self.last_result: dict[str, Any] | None = None

    def complete(self, account: dict[str, Any], prompt: str) -> dict[str, Any]:
        text = f"[mock:{account.get('label')}] Recebi: {prompt[:400]}"
        result = {
            "text": text,
            "model": "muse-spark",
            "usage": {
                "prompt_tokens": max(1, len(prompt.split())),
                "completion_tokens": max(1, len(text.split())),
                "total_tokens": max(2, len(prompt.split()) + len(text.split())),
            },
        }
        self.last_result = result
        return result

    def stream(self, account: dict[str, Any], prompt: str):
        result = self.complete(account, prompt)
        yield result["text"]

    def quota(self, account: dict[str, Any], sealed: dict[str, Any]) -> dict[str, Any]:
        return {"found": False, "raw": "mock"}

    def close(self) -> None:
        return None


# --------------------------------------------------------------------------
# JS injetado na página
# --------------------------------------------------------------------------
_POLL_JS = r"""() => {
  const els = [...document.querySelectorAll('*')].filter((e) => {
    const s = getComputedStyle(e);
    return (s.overflowY === 'auto' || s.overflowY === 'scroll')
      && e.scrollHeight > e.clientHeight + 100;
  });
  els.sort((a, b) => b.scrollHeight - a.scrollHeight);
  if (els[0]) els[0].scrollTop = els[0].scrollHeight;
  const scope = document.querySelector('main,[class*="chat-scroll"],[class*="hatch-chat-scroll"]') || document.body;
  const all = [...scope.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]')];
  const agents = all.filter((b) => /hatch-agent-bubble-bg/.test(b.className || ''));
  const nonEmpty = agents.filter((b) => ((b.innerText || '').trim().length) > 0);
  let lastUser = -1;
  all.forEach((b, i) => {
    if (/chat-user-bubble/.test(b.className || '')) lastUser = i;
  });
  const after = all.slice(lastUser + 1)
    .filter((b) => /hatch-agent-bubble-bg/.test(b.className || ''));
  const afterNonEmpty = after.filter((b) => ((b.innerText || '').trim().length) > 0);
  const lastAfter = afterNonEmpty[afterNonEmpty.length - 1];
  const stop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
    || document.querySelector('button[aria-label*="Stop" i]')
    || document.querySelector('button[aria-label*="停止"]'));
  const users = all.filter((b) => /chat-user-bubble/.test(b.className || '')).length;
  const lastUserBubble = all.filter((b) => /chat-user-bubble/.test(b.className || '')).pop();
  return JSON.stringify({
    cnt: nonEmpty.length,
    txt: nonEmpty.length ? (nonEmpty[nonEmpty.length - 1].innerText || '').trim() : '',
    after_cnt: afterNonEmpty.length,
    after_txt: lastAfter ? (lastAfter.innerText || '').trim() : '',
    stop,
    users,
    last_user_txt: lastUserBubble ? (lastUserBubble.innerText || '').trim() : '',
  });
}"""

_SET_INPUT_JS = r"""(prompt) => {
  const visible = (e) => e && e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden';
  let ta = document.activeElement;
  if (!ta || !ta.matches('textarea') || !visible(ta)) {
    ta = [...document.querySelectorAll('textarea')].find(visible);
  }
  if (!ta) return 'no-textarea';
  ta.scrollIntoView({ block: 'center' });
  ta.focus();
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
  setter.call(ta, prompt);
  ta.dispatchEvent(new Event('input', { bubbles: true }));
  ta.dispatchEvent(new Event('change', { bubbles: true }));
  return (ta.value || '').length ? 'set' : 'empty';
}"""

_CLICK_SEND_JS = r"""() => {
  const visible = (e) => e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden';
  const ta = document.querySelector('textarea');
  if (!ta) return 'no-textarea';
  const label = /^(?:send(?:\s+message)?|enviar(?:\s+mensagem)?|发送(?:消息)?)$/i;
  const testId = /^(?:hatch-composer-send-button|composer-send-button|send-button)$/i;
  const isSend = (b) => {
    if (!visible(b) || b.closest('aside,nav,[role="navigation"],'
      + 'div[class*="chat-user-bubble"],div[class*="group/msg"],'
      + 'div[class*="hatch-chat-groupable-bubble"]')) return false;
    return label.test((b.getAttribute('aria-label') || '').trim())
      || testId.test((b.getAttribute('data-testid') || '').trim())
      || label.test((b.innerText || '').trim());
  };
  for (let r = ta.parentElement; r && r !== document.body; r = r.parentElement) {
    const b = [...r.querySelectorAll('button,[role="button"]')].find(isSend);
    if (b) {
      if (b.disabled || b.matches(':disabled') || b.getAttribute('aria-disabled') === 'true') {
        return 'disabled';
      }
      b.click();
      return 'clicked';
    }
    if (r.matches('form,main,[role="main"]')) break;
  }
  return 'no-button';
}"""

_READY_JS = r"""() => {
  if (document.readyState !== 'complete') return 'loading';
  const ta = document.querySelector('textarea');
  if (!ta) return 'no-ta';
  const h = document.querySelector('[data-hatch-shell-hydration-state]');
  if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return 'hydrating';
  const body = document.body ? (document.body.innerText || '') : '';
  if (body.indexOf('Connecting...') !== -1) return 'connecting';
  if (ta.disabled) return 'input-disabled';
  return 'ready';
}"""

_RESET_JS = r"""(forChat) => {
  const dialog = document.querySelector('[role="dialog"]');
  if (dialog) {
    const b = dialog.querySelector('button[aria-label*="close" i],button');
    if (b) b.click();
  }
  const scope = document.querySelector('main,[class*="chat-scroll"],[class*="hatch-chat-scroll"]') || document.body;
  const count = scope.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length;
  const hasAtts = document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]').length > 0;
  const hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
    || document.querySelector('button[aria-label*="Stop" i]')
    || document.querySelector('button[aria-label*="停止"]'));
  const body = document.body ? (document.body.innerText || '') : '';
  const stuck = body.indexOf('Still sending') !== -1 || body.indexOf('Connecting...') !== -1;
  if (hasStop || stuck || hasAtts) return true;
  if (forChat) return count >= 24;
  return location.pathname !== '/thread/new' || count > 0;
}"""


class _PlaywrightWorker(threading.Thread):
    """Dono exclusivo do browser/página (objetos sync do Playwright são thread-bound)."""

    def __init__(self) -> None:
        super().__init__(daemon=True, name="muse-playwright")
        self.jobs: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._start_lock = threading.Lock()
        self._launched = False
        self._error: BaseException | None = None

    def ensure_started(self) -> None:
        with self._start_lock:
            if not self._launched:
                self.start()
                self._launched = True
        if not self._ready.wait(90):
            raise RuntimeError("Playwright não iniciou em 90s")
        if self._error is not None:
            raise RuntimeError(f"Playwright falhou: {self._error}")

    def run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--disable-background-networking",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
            )
            self._ready.set()
        except BaseException as exc:  # noqa: BLE001
            self._error = exc
            self._ready.set()
            return

        while True:
            item = self.jobs.get()
            if item is None:
                break
            fn, args, box = item
            try:
                box["result"] = fn(*args)
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                box["done"].set()

        try:
            self._browser.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._pw.stop()
        except Exception:  # noqa: BLE001
            pass

    def start_job(self, fn, *args) -> dict[str, Any]:
        self.ensure_started()
        box: dict[str, Any] = {"done": threading.Event()}
        self.jobs.put((fn, args, box))
        return box

    def submit(self, fn, *args, timeout: float = 300.0):
        box = self.start_job(fn, *args)
        if not box["done"].wait(timeout):
            raise TimeoutError("operação do navegador excedeu o tempo limite")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def shutdown(self) -> None:
        if self._launched:
            self.jobs.put(None)


class PlaywrightClient:
    mode = "playwright"

    def __init__(self) -> None:
        self._worker = _PlaywrightWorker()
        self._contexts: dict[str, dict[str, Any]] = {}
        self._active_ctx = None
        self._active_thread_url: str | None = None
        self.last_result: dict[str, Any] | None = None

    # ---------------- API pública ----------------
    def complete(self, account: dict[str, Any], prompt: str,
                 thread_url: str | None = None) -> dict[str, Any]:
        sealed = self._sealed_for(account)
        return self._worker.submit(
            self._complete_sync, account, sealed, prompt, thread_url, timeout=300,
        )

    def probe(self, account: dict[str, Any], sealed: dict[str, Any]) -> dict[str, Any]:
        return self._worker.submit(self._probe_sync, account, sealed, timeout=180)

    def quota(self, account: dict[str, Any], sealed: dict[str, Any]) -> dict[str, Any]:
        return self._worker.submit(self._quota_sync, account, sealed, timeout=120)

    def close(self) -> None:
        self._worker.shutdown()

    # ---------------- cofre ----------------
    def _sealed_for(self, account: dict[str, Any]) -> dict[str, Any]:
        vault = getattr(self, "_vault", None)
        if vault is None:
            raise RuntimeError("cofre não vinculado ao PlaywrightClient")
        raw = vault.get_account(account["id"])
        if not raw:
            raise RuntimeError("conta não encontrada no cofre")
        return vault.unseal(raw)

    def bind_vault(self, vault) -> None:
        self._vault = vault

    # ---------------- worker: browser ----------------
    def _fingerprint(self, sealed: dict[str, Any]) -> str:
        raw = json.dumps(
            {
                "cookies": sorted(_cookie_map(sealed).items()),
                "ua": sealed.get("user_agent") or "",
                "proxy": sealed.get("proxy") or None,
            },
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _close_ctx(self, account_id: str | None = None) -> None:
        ids = list(self._contexts) if account_id is None else [account_id]
        for aid in ids:
            entry = self._contexts.pop(aid, None)
            if not entry:
                continue
            try:
                entry["ctx"].close()
            except Exception:  # noqa: BLE001
                pass
        self._active_ctx = None

    def _ensure_page(self, account: dict[str, Any], sealed: dict[str, Any],
                     thread_url: str | None = None):
        browser = self._worker._browser
        aid = account["id"]
        fp = self._fingerprint(sealed)
        target = thread_url or THREAD_URL
        self._active_thread_url = None

        def mark(page) -> str:
            url = page.url or ""
            if "/thread/" in url and not url.rstrip("/").endswith("/thread/new"):
                self._active_thread_url = url
            return self._active_thread_url or ""

        entry = self._contexts.get(aid)
        if entry and entry.get("fingerprint") == fp:
            try:
                page = entry["page"]
                if page.url != target:
                    page.goto(target, wait_until="domcontentloaded", timeout=60000)
                if self._wait_ready(page, timeout=12 if thread_url else 45):
                    self._wait_thread_loaded(page, thread_url)
                    entry["last_used"] = time.time()
                    self._active_ctx = entry["ctx"]
                    mark(page)
                    return page
            except Exception:  # noqa: BLE001
                pass
        self._close_ctx(aid)

        kwargs: dict[str, Any] = {
            "storage_state": storage_state_from(sealed),
            "user_agent": sealed.get("user_agent") or UA_DEFAULT,
            "viewport": {"width": 1440, "height": 900},
        }
        proxy = _proxy_options(sealed.get("proxy"))
        if proxy:
            kwargs["proxy"] = proxy
        ctx = browser.new_context(**kwargs)
        page = ctx.new_page()
        self._contexts[aid] = {
            "ctx": ctx, "page": page, "fingerprint": fp, "last_used": time.time(),
        }
        self._active_ctx = ctx
        if len(self._contexts) > 3:
            oldest = min(self._contexts, key=lambda k: self._contexts[k]["last_used"])
            if oldest != aid:
                self._close_ctx(oldest)
                self._active_ctx = ctx
        page.goto(target, wait_until="domcontentloaded", timeout=60000)
        if not self._wait_ready(page, timeout=45):
            body = ""
            try:
                body = (page.evaluate("document.body ? document.body.innerText.slice(0,1200) : ''") or "").lower()
            except Exception:  # noqa: BLE001
                pass
            self._close_ctx(aid)
            if any(x in body for x in ("log in", "sign in", "create an account", "登录")):
                raise MuseAuthError("muse.ai deslogou a conta; reimporte os cookies")
            raise RuntimeError("muse.ai não carregou o composer (timeout)")
        if thread_url:
            page.wait_for_timeout(500)
            if page.url.rstrip("/").endswith("/thread/new"):
                self._close_ctx(aid)
                raise RuntimeError("a thread do muse.ai não está mais disponível")
            self._wait_thread_loaded(page, thread_url)
        mark(page)
        return page

    def _wait_ready(self, page, timeout: float = 30.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if page.evaluate(_READY_JS) == "ready":
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.15)
        return False

    def _wait_thread_loaded(self, page, thread_url: str | None, timeout: float = 30.0) -> None:
        if not thread_url:
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                count = int(page.evaluate(
                    "() => document.querySelectorAll('.hatch-chat-groupable-bubble').length"
                ) or 0)
                if count > 0:
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.25)
        raise RuntimeError("a thread do muse.ai não carregou o histórico")

    def _reset_for_chat(self, page, keep_thread: bool = True) -> None:
        # Fecha diálogos/limpa o composer. A navegação para a thread certa já
        # foi feita em _ensure_page; não navegar de novo evita criar thread nova.
        try:
            page.evaluate(_RESET_JS, True)
        except Exception:  # noqa: BLE001
            pass
        if keep_thread:
            return

    def _poll(self, page) -> dict[str, Any]:
        try:
            raw = page.evaluate(_POLL_JS)
            return json.loads(raw) if raw else {}
        except Exception:  # noqa: BLE001
            return {}

    def _wait_idle(self, page, timeout: float = 30.0) -> bool:
        """Espera o botão Stop sumir antes de mandar outra mensagem na thread."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data = self._poll(page)
                if not data.get("stop"):
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)
        return False

    def _send(self, page, prompt: str, base_users: int = 0) -> None:
        state = page.evaluate(_SET_INPUT_JS, prompt)
        if state != "set":
            raise RuntimeError(f"não consegui preencher o composer ({state})")
        clicked = False
        deadline = time.time() + 4
        while time.time() < deadline:
            res = page.evaluate(_CLICK_SEND_JS)
            if res == "clicked":
                clicked = True
                break
            time.sleep(0.1)
        if not clicked:
            page.keyboard.press("Enter")
        # Confirma que a mensagem saiu: o textarea esvaziou E uma nova bolha
        # do usuário apareceu com o texto do prompt. Em thread existente,
        # users > 0 sozinho não prova e uma bolha otimista pode desaparecer.
        signature = " ".join(prompt.split())[:40]
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(0.25)
            try:
                empty = page.evaluate(
                    "() => !((document.querySelector('textarea')||{}).value || '').trim()"
                )
                data = self._poll(page)
                users = int(data.get("users") or 0)
                last_user = " ".join((data.get("last_user_txt") or "").split())
                if empty and users > base_users and signature in last_user:
                    time.sleep(0.5)
                    again = self._poll(page)
                    last_again = " ".join((again.get("last_user_txt") or "").split())
                    if int(again.get("users") or 0) > base_users and signature in last_again:
                        return
            except Exception:  # noqa: BLE001
                pass
        raise RuntimeError("o muse.ai não aceitou a mensagem (envio não confirmado)")

    def _read_cookies(self) -> tuple[dict[str, str], dict[str, int]]:
        values: dict[str, str] = {}
        expires: dict[str, int] = {}
        ctx = self._active_ctx
        if ctx is None:
            return values, expires
        try:
            for c in ctx.cookies():
                name = c.get("name")
                if not name:
                    continue
                values[name] = c.get("value") or ""
                exp = c.get("expires", -1)
                if exp and exp > 0:
                    expires[name] = int(exp)
        except Exception:  # noqa: BLE001
            pass
        return values, expires

    def _complete_sync(
        self, account: dict[str, Any], sealed: dict[str, Any], prompt: str,
        thread_url: str | None = None,
    ) -> dict[str, Any]:
        return self._stream_sync(account, sealed, prompt, lambda _delta: None, thread_url)

    def stream(self, account: dict[str, Any], prompt: str,
               thread_url: str | None = None):
        """Generator que devolve deltas reais conforme o muse.ai escreve."""
        sealed = self._sealed_for(account)
        q: queue.Queue = queue.Queue()
        box = self._worker.start_job(
            self._stream_sync, account, sealed, prompt, q.put, thread_url,
        )
        while True:
            try:
                item = q.get(timeout=0.1)
            except queue.Empty:
                if box["done"].is_set():
                    break
                continue
            if item is None:
                break
            yield item
        if not box["done"].is_set():
            box["done"].wait(5)
        if "error" in box:
            raise box["error"]
        self.last_result = box.get("result")
        return self.last_result

    def _stream_sync(
        self,
        account: dict[str, Any],
        sealed: dict[str, Any],
        prompt: str,
        emit,
        thread_url: str | None = None,
    ) -> dict[str, Any]:
        try:
            page = self._ensure_page(account, sealed, thread_url=thread_url)
            self._reset_for_chat(page, keep_thread=True)
            if not self._wait_idle(page, timeout=30):
                raise RuntimeError("thread ainda está gerando; tente de novo em instantes")
            base = self._poll(page)
            base_users = int(base.get("users") or 0)

            self._send(page, prompt, base_users)

            deadline = time.time() + 180
            last_text = ""
            stable_since = None
            got_user = False
            while time.time() < deadline:
                time.sleep(0.12)
                data = self._poll(page)
                if not got_user and int(data.get("users") or 0) > base_users:
                    got_user = True
                text = (data.get("after_txt") or "").strip()
                if got_user and text:
                    if text != last_text:
                        delta = text[len(last_text):] if text.startswith(last_text) else text
                        if delta:
                            emit(delta)
                        last_text = text
                        stable_since = time.time()
                    elif stable_since is not None:
                        idle = time.time() - stable_since
                        # Só encerra quando o Stop sumiu. Stop visível = ainda gerando.
                        if not data.get("stop") and idle > 3.0:
                            break
                        if idle > 30.0:
                            break
            if not last_text:
                raise RuntimeError("muse.ai não retornou resposta (timeout ou sessão inválida)")

            try:
                self._active_thread_url = page.url
            except Exception:  # noqa: BLE001
                pass
            cookies, expires = self._read_cookies()
            return {
                "text": last_text,
                "model": "muse-spark",
                "usage": {
                    "prompt_tokens": max(1, len(prompt.split())),
                    "completion_tokens": max(1, len(last_text.split())),
                    "total_tokens": max(2, len(prompt.split()) + len(last_text.split())),
                },
                "cookies": cookies,
                "cookies_exp": expires,
                "thread_url": self._active_thread_url or page.url,
                "title": page.title(),
            }
        finally:
            try:
                emit(None)
            except Exception:  # noqa: BLE001
                pass

    def _attachments(self, page) -> list[dict[str, Any]]:
        try:
            raw = page.evaluate(_ATT_JS)
            return json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001
            return []

    def _attached_count(self, page) -> int:
        try:
            return int(page.evaluate(_ATTACHED_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _clear_attachments(self, page) -> None:
        try:
            page.evaluate(_CLEAR_ATTACHMENTS_JS)
            time.sleep(0.3)
        except Exception:  # noqa: BLE001
            pass

    def _attach_refs(self, page, references: list[Any]) -> tuple[list[Path], set[str]]:
        import base64
        import hashlib
        import uuid as _uuid

        files: list[Path] = []
        hashes: set[str] = set()
        total = 0
        for index, ref in enumerate(references, 1):
            data, mime = normalize_reference(ref)
            total += len(data)
            if len(data) > MAX_REF_BYTES:
                raise ValueError(f"referência {index} maior que 40 MiB")
            if total > MAX_REF_TOTAL:
                raise ValueError("referências somam mais de 100 MiB")
            ext = MIME_EXT.get(mime) or ".bin"
            path = UPLOAD_DIR / f"ref_{_uuid.uuid4().hex}{ext}"
            path.write_bytes(data)
            files.append(path)
            hashes.add(hashlib.sha256(data).hexdigest())

        self._clear_attachments(page)
        deadline = time.time() + max(30.0, 15.0 * len(files))
        for expected, path in enumerate(files, 1):
            page.locator('input[type=file]').last.set_input_files(str(path))
            retried = False
            retry_at = time.time() + 8.0
            while time.time() < deadline:
                if self._attached_count(page) >= expected:
                    break
                if not retried and time.time() >= retry_at:
                    retried = True
                    page.locator('input[type=file]').last.set_input_files(str(path))
                time.sleep(0.3)
            else:
                raise RuntimeError(
                    f"anexo {expected}/{len(files)} não confirmado no composer"
                )
            if expected < len(files):
                time.sleep(0.25)
        time.sleep(0.5)
        return files, hashes

    def _extract(self, page, src: str) -> tuple[bytes, str]:
        import base64

        raw = page.evaluate(_EXTRACT_JS, src)
        try:
            info = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:  # noqa: BLE001
            info = {"ok": False, "err": "resposta inválida"}
        if not info.get("ok"):
            raise RuntimeError(f"não consegui baixar a mídia: {info.get('err')}")
        return base64.b64decode(info["b64"]), info.get("mime") or ""

    def _full_image_src(self, page, att: dict[str, Any]) -> dict[str, Any] | None:
        """Abre o viewer e devolve a maior imagem, SEM fechar (o blob morre ao fechar)."""
        src = att.get("src") or ""
        w, h = int(att.get("w") or 0), int(att.get("h") or 0)
        if not src or not w or max(w, h) >= 1000:
            return None
        try:
            opened = page.evaluate(_OPEN_VIEWER_JS, src)
        except Exception:  # noqa: BLE001
            return None
        if opened != "clicked":
            return None
        best, stable = None, 0
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                raw = page.evaluate(_VIEWER_IMG_JS, {"src": src, "minW": w})
                cur = json.loads(raw) if raw else None
            except Exception:  # noqa: BLE001
                cur = None
            if not cur:
                continue
            if best and cur["src"] == best["src"]:
                stable += 1
                if stable >= 2:
                    return cur
            else:
                best, stable = cur, 0
        return best

    def _close_viewer(self, page) -> None:
        try:
            page.evaluate(_CLOSE_VIEWER_JS)
        except Exception:  # noqa: BLE001
            pass

    def generate(
        self,
        account: dict[str, Any],
        prompt: str,
        expect: str = "image",
        references: list[Any] | None = None,
        timeout: float = 240,
    ) -> dict[str, Any]:
        sealed = self._sealed_for(account)
        return self._worker.submit(
            self._generate_sync, account, sealed, prompt, expect,
            list(references or []), float(timeout), timeout=timeout + 120,
        )

    def _generate_sync(
        self,
        account: dict[str, Any],
        sealed: dict[str, Any],
        prompt: str,
        expect: str,
        references: list[Any],
        timeout: float,
    ) -> dict[str, Any]:
        import hashlib
        import uuid as _uuid

        page = self._ensure_page(account, sealed)
        page.goto(THREAD_URL, wait_until="domcontentloaded", timeout=60000)
        if not self._wait_ready(page, timeout=45):
            raise RuntimeError("muse.ai não carregou o composer para geração")

        files: list[Path] = []
        upload_hashes: set[str] = set()
        try:
            if references:
                files, upload_hashes = self._attach_refs(page, references)
            else:
                self._clear_attachments(page)

            before = self._attachments(page)
            baseline = {
                a.get(k) for a in before for k in ("src", "vSrc", "iSrc") if a.get(k)
            }
            base_agent = int(self._poll(page).get("cnt") or 0)
            self._send(page, prompt)

            deadline = time.time() + timeout
            candidate: dict[str, Any] | None = None
            stable_src, stable_n = "", 0
            last_check = 0.0

            while time.time() < deadline:
                time.sleep(0.8)
                atts = self._attachments(page)
                matching = []
                for a in atts:
                    src = a.get("src") or ""
                    if not src or src in baseline:
                        continue
                    if expect == "video":
                        ok = (
                            bool(a.get("hasVideo"))
                            or bool(a.get("vSrc"))
                            or src.endswith((".mp4", ".webm", ".mov"))
                        )
                    else:
                        ok = (
                            "image" in (a.get("tid") or "").lower()
                            or (
                                not a.get("hasVideo")
                                and not src.endswith((".mp4", ".webm", ".mov"))
                            )
                        )
                    if ok:
                        matching.append(a)
                if matching:
                    att = matching[-1]
                    src = att.get("src") or ""
                    w, h = int(att.get("w") or 0), int(att.get("h") or 0)
                    if (w > 0 and h > 0) or (src == stable_src and stable_n >= 2):
                        candidate = att
                        break
                    if src == stable_src:
                        stable_n += 1
                    else:
                        stable_src, stable_n = src, 0

                now = time.time()
                if not candidate and now - last_check > 10:
                    last_check = now
                    data = self._poll(page)
                    text = (data.get("txt") or "").strip().lower()
                    if int(data.get("cnt") or 0) > base_agent and text:
                        if any(p in text for p in _REFUSAL_PATTERNS):
                            raise RuntimeError(
                                "o muse.ai recusou gerar: " + text[-300:]
                            )

            if not candidate:
                raise RuntimeError("tempo esgotado sem novo resultado de mídia")

            selected = (candidate.get("vSrc") if expect == "video" else None) or candidate.get("src") or ""
            out_w, out_h = candidate.get("w"), candidate.get("h")

            if expect == "image":
                full = self._full_image_src(page, candidate)
                try:
                    if full:
                        try:
                            data, mime = self._extract(page, full["src"])
                            selected, out_w, out_h = full["src"], full["w"], full["h"]
                        except Exception:  # noqa: BLE001
                            data, mime = self._extract(page, selected)
                    else:
                        data, mime = self._extract(page, selected)
                finally:
                    self._close_viewer(page)
            else:
                data, mime = self._extract(page, selected)

            if hashlib.sha256(data).hexdigest() in upload_hashes:
                raise RuntimeError("o resultado retornado é igual ao anexo enviado")

            ext = MIME_EXT.get((mime or "").lower()) or Path(selected.split("?")[0]).suffix or ".bin"
            kind = "video" if ext in (".mp4", ".webm", ".mov", ".3gp") else "image"
            if expect == "video" and kind != "video":
                raise RuntimeError(f"esperava vídeo, recebi {kind} ({ext})")
            name = _uuid.uuid4().hex + ext
            path = MEDIA_DIR / name
            path.write_bytes(data)

            cookies, expires = self._read_cookies()
            return {
                "path": str(path),
                "filename": name,
                "size": len(data),
                "mime": mime,
                "kind": kind,
                "w": out_w,
                "h": out_h,
                "attachment": candidate.get("tid"),
                "cookies": cookies,
                "cookies_exp": expires,
            }
        finally:
            for path in files:
                try:
                    path.unlink()
                except OSError:
                    pass

    def _quota_sync(self, account: dict[str, Any], sealed: dict[str, Any]) -> dict[str, Any]:
        page = self._ensure_page(account, sealed)
        try:
            page.goto(THREAD_URL, wait_until="domcontentloaded", timeout=60000)
            if not self._wait_ready(page, timeout=45):
                raise RuntimeError("muse.ai não carregou para ler a quota")
            page.wait_for_timeout(2500)
            try:
                page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
            clicked = False
            for attempt in range(3):
                try:
                    page.locator('[data-testid="hatch-dock-more"]').first.click(timeout=10000)
                except Exception:
                    for _ in range(40):
                        if page.evaluate(_QUOTA_OPEN_JS):
                            break
                        time.sleep(0.15)
                    else:
                        raise RuntimeError("botão Settings não encontrado")
                page.wait_for_timeout(900)
                for _ in range(20):
                    if page.evaluate(_QUOTA_MENU_JS):
                        clicked = True
                        break
                    time.sleep(0.15)
                if clicked:
                    break
                try:
                    page.keyboard.press("Escape")
                except Exception:  # noqa: BLE001
                    pass
                page.wait_for_timeout(500)
            if not clicked:
                raise RuntimeError("item Settings não encontrado no menu")
            deadline = time.time() + 15
            while time.time() < deadline:
                parsed = parse_quota(page.evaluate(_QUOTA_DIALOG_JS) or "")
                if parsed.get("found"):
                    return parsed
                time.sleep(0.2)
            raise RuntimeError("painel de Usage não abriu")
        finally:
            try:
                page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
            # O menu do Settings pode ficar em estado meio fechado no React;
            # descartar o contexto evita leituras seguintes herdarem a UI.
            self._close_ctx(account["id"])

    def _probe_sync(self, account: dict[str, Any], sealed: dict[str, Any]) -> dict[str, Any]:
        page = self._ensure_page(account, sealed)
        shot = DATA / ("probe_" + account["id"] + ".png")
        html = DATA / ("probe_" + account["id"] + ".html")
        try:
            page.screenshot(path=str(shot), full_page=False)
        except Exception:  # noqa: BLE001
            pass
        try:
            html.write_text(page.content(), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        return {
            "title": page.title(),
            "url": page.url,
            "screenshot": str(shot),
            "html": str(html),
        }


def get_client(mode: str):
    if mode == "playwright":
        return PlaywrightClient()
    return MockClient()
