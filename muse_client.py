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
import os
import queue
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

try:  # Usa o armazenamento de certificados do Windows (proxy corporativo).
    import truststore

    truststore.inject_into_ssl()
except Exception:  # pragma: no cover - opcional
    pass

DATA = Path(os.environ.get("MUSE_ROUTER_DATA_DIR") or (Path(__file__).resolve().parent / "data")).resolve()
DATA.mkdir(parents=True, exist_ok=True)

SITE = "https://muse.ai"
THREAD_URL = SITE + "/thread/new"
UA_DEFAULT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)

# Cookies de handshake do login nativo (valem ~10 min) não devem ir para o cofre.
EPHEMERAL_AUTH_COOKIES = frozenset({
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
ONE_TAP_COOKIE = "__Host-hatch_one_tap"
DEVICE_COOKIE = "hatch_native_auth_device"
# Renovação One-Tap: hatch_sess (30d) e device (30d) entram em janela com 15d;
# __Host-hatch_one_tap (90d) com 30d.
SESS_RENEW_THRESHOLD = 15 * 86400
DEVICE_RENEW_THRESHOLD = 15 * 86400
ONETAP_RENEW_THRESHOLD = 30 * 86400

# Limites de mídia do muse.ai (Muse Image 2 / Muse Video 2).
MUSE_IMAGE_INLINE_BUDGET_BYTES = 7 * 1024 * 1024  # teto real ~8 MiB; margem de 1 MiB
MAX_REFERENCE_IMAGES = 10
MAX_REFERENCE_IMAGE_BYTES = 40 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 100 * 1024 * 1024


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
        name = c.get("name")
        if not name or name in EPHEMERAL_AUTH_COOKIES:
            continue
        domain = c.get("domain") or ".muse.ai"
        if name.startswith("__Host-"):
            domain = "muse.ai"
        cookies.append({
            "name": name,
            "value": c.get("value"),
            "domain": domain,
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


def _clean_auth_cookies(
    cookies: dict[str, str] | None,
    expires: dict[str, int] | None = None,
) -> tuple[dict[str, str], dict[str, int]]:
    ck = {
        k: v for k, v in (cookies or {}).items()
        if v and k not in EPHEMERAL_AUTH_COOKIES
    }
    ce: dict[str, int] = {}
    for k, v in (expires or {}).items():
        if k in EPHEMERAL_AUTH_COOKIES:
            continue
        try:
            iv = int(float(v))
        except (TypeError, ValueError):
            continue
        if iv > 0:
            ce[k] = iv
    return ck, ce


def _needs_one_tap_renewal(
    cookies: dict[str, str] | None,
    expires: dict[str, int] | None = None,
    now: float | None = None,
) -> bool:
    ck = cookies or {}
    if not ck.get(ONE_TAP_COOKIE):
        return False
    ce = expires or {}
    now_ts = int(time.time() if now is None else now)
    ot_exp = ce.get(ONE_TAP_COOKIE)
    if ot_exp and int(ot_exp) <= now_ts:
        return False
    if not ck.get("hatch_sess"):
        return True
    sess_exp = ce.get("hatch_sess")
    if sess_exp and (int(sess_exp) - now_ts) < SESS_RENEW_THRESHOLD:
        return True
    dev_exp = ce.get(DEVICE_COOKIE)
    if ck.get(DEVICE_COOKIE) and dev_exp and (int(dev_exp) - now_ts) < DEVICE_RENEW_THRESHOLD:
        return True
    if ot_exp and (int(ot_exp) - now_ts) < ONETAP_RENEW_THRESHOLD:
        return True
    return False


def _harvest(response, cookies: dict[str, str], expires: dict[str, int]) -> bool:
    """Coleta Set-Cookie do response (inclui rotação com Max-Age=0 + novo valor)."""
    changed = False
    raw_list: list[str] = []
    raw_obj = getattr(response, "raw", None)
    raw_headers = getattr(raw_obj, "headers", None)
    if raw_headers is not None:
        if hasattr(raw_headers, "getlist"):
            raw_list = list(raw_headers.getlist("Set-Cookie") or [])
        elif hasattr(raw_headers, "get_all"):
            raw_list = list(raw_headers.get_all("Set-Cookie") or [])
    if raw_list:
        from http.cookies import SimpleCookie
        from email.utils import parsedate_to_datetime

        for header in raw_list:
            sc = SimpleCookie()
            try:
                sc.load(header)
            except Exception:  # noqa: BLE001
                continue
            for name, morsel in sc.items():
                value = morsel.value
                if not value:
                    continue
                if cookies.get(name) != value:
                    changed = True
                cookies[name] = value
                exp: float | None = None
                max_age = str(morsel["max-age"] or "").strip()
                if max_age:
                    try:
                        exp = time.time() + int(max_age)
                    except ValueError:
                        exp = None
                if exp is None:
                    exp_raw = str(morsel["expires"] or "").strip()
                    if exp_raw:
                        try:
                            exp = parsedate_to_datetime(exp_raw).timestamp()
                        except Exception:  # noqa: BLE001
                            exp = None
                if exp and exp > time.time():
                    expires[name] = int(exp)
        return changed

    for c in response.cookies:
        if not c.value:
            continue
        if cookies.get(c.name) != c.value:
            changed = True
        cookies[c.name] = c.value
        if c.expires:
            expires[c.name] = int(float(c.expires))
    return changed


def _renew_one_tap(
    cookies: dict[str, str],
    expires: dict[str, int] | None,
    proxy: Any = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Renova hatch_sess (+30d) e __Host-hatch_one_tap (+90d) pelo fluxo nativo One-Tap.

    O `/api/session` só renova `hatch_vml` (~48h). O login principal só é
    estendido por `/api/auth/native/*`, que usa o cookie __Host-hatch_one_tap.
    """
    import requests
    from urllib.parse import urlsplit

    base_cookies, base_exp = _clean_auth_cookies(cookies, expires)
    if not base_cookies.get(ONE_TAP_COOKIE):
        raise MuseAuthError("conta sem __Host-hatch_one_tap; não dá para renovar sem reimportar")
    flow = {k: v for k, v in base_cookies.items() if k not in ("hatch_sess", "hatch_vml")}
    flow_exp: dict[str, int] = {k: v for k, v in base_exp.items() if k in flow}
    proxies = _requests_proxies(proxy)
    ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
    base_headers = {
        "User-Agent": ua,
        "Accept": "*/*",
        "Content-Type": "application/json",
        "Origin": SITE,
        "Referer": SITE + "/login",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }

    def post_native(endpoint: str, payload: dict[str, Any],
                    csrf_token: str | None = None, req_timeout: float | None = None):
        hdrs = dict(base_headers)
        if csrf_token:
            hdrs["X-Hatch-CSRF-Token"] = csrf_token
        hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in flow.items() if v)
        try:
            resp = requests.post(
                f"{SITE}/api/auth/native/{endpoint}",
                headers=hdrs,
                data=json.dumps(payload),
                timeout=req_timeout or timeout,
                allow_redirects=False,
                proxies=proxies,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"One-Tap /{endpoint} falhou na rede ({type(exc).__name__})") from None
        _harvest(resp, flow, flow_exp)
        return resp

    r_restart = post_native("restart", {})
    if r_restart.status_code not in (200, 201):
        raise RuntimeError(f"One-Tap /restart HTTP {r_restart.status_code}")
    try:
        j_restart = r_restart.json()
    except ValueError:
        raise RuntimeError("One-Tap /restart retornou não-JSON") from None
    csrf = j_restart.get("csrf_token") if isinstance(j_restart, dict) else None
    if not isinstance(csrf, str) or not csrf:
        raise RuntimeError("One-Tap /restart sem csrf_token")
    saved_accounts = j_restart.get("saved_accounts") if isinstance(j_restart, dict) else None
    if not isinstance(saved_accounts, list) or not saved_accounts:
        r_saved = post_native("saved-accounts", {}, csrf_token=csrf)
        if r_saved.status_code != 200:
            raise RuntimeError(f"One-Tap /saved-accounts HTTP {r_saved.status_code}")
        try:
            j_saved = r_saved.json()
        except ValueError:
            raise RuntimeError("One-Tap /saved-accounts retornou não-JSON") from None
        saved_accounts = j_saved.get("saved_accounts") if isinstance(j_saved, dict) else None
    candidate = next((
        item for item in (saved_accounts or [])
        if isinstance(item, dict)
        and isinstance(item.get("saved_account_id"), str)
        and item["saved_account_id"]
        and item.get("one_tap_available", True) is not False
    ), None)
    if not candidate:
        raise MuseAuthError("One-Tap indisponível/expirou; faça login no muse.ai e reimporte")
    r_login = post_native(
        "one-tap-login",
        {
            "saved_account_id": candidate["saved_account_id"],
            "security_key_related_origins": False,
        },
        csrf_token=csrf,
        req_timeout=max(20.0, timeout),
    )
    if r_login.status_code not in (200, 201, 302, 303):
        raise MuseAuthError(f"One-Tap login recusado (HTTP {r_login.status_code})")
    if r_login.status_code in (200, 201):
        try:
            j_login = r_login.json()
        except ValueError:
            j_login = {}
        if isinstance(j_login, dict):
            if j_login.get("one_tap") == "unavailable":
                raise MuseAuthError(
                    f"One-Tap indisponível ({j_login.get('reason') or 'unavailable'})"
                )
            if j_login.get("registration_state") == "two_factor_required":
                raise MuseAuthError("One-Tap pediu 2FA; reimporte a sessão")
            if j_login.get("reactivation_required") is True:
                raise MuseAuthError("conta precisa ser reativada no site do muse.ai")
    if not flow.get("hatch_sess"):
        raise MuseAuthError("One-Tap não devolveu novo hatch_sess")
    merged = {
        **{k: v for k, v in base_cookies.items() if k not in ("hatch_sess", "hatch_vml")},
        **{k: v for k, v in flow.items() if v},
    }
    merged_exp = {
        **{k: v for k, v in base_exp.items() if k not in ("hatch_sess", "hatch_vml")},
        **flow_exp,
    }
    merged, merged_exp = _clean_auth_cookies(merged, merged_exp)
    return {
        "ok": True,
        "one_tap_renewed": True,
        "cookies": merged,
        "cookies_exp": merged_exp,
        "display_label": candidate.get("display_label"),
    }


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
    allow_one_tap: bool = True,
) -> dict[str, Any]:
    """Renova a sessão sem abrir navegador.

    Duas camadas:
      1. One-Tap (`/api/auth/native/*`) renova `hatch_sess` (+30d) e
         `__Host-hatch_one_tap` (+90d) quando entram na janela de renovação ou
         quando `/api/session` responde 401;
      2. `/api/session` renova `hatch_vml` (~48h) e acorda a VM do workspace.

    Devolve `cookies` (dict nome→valor) e `cookies_exp` para o cofre persistir.
    """
    import requests

    raw_cookies = _cookie_map(sealed)
    expires_initial: dict[str, int] = {}
    for c in sealed.get("cookies") or []:
        if c.get("name") and c.get("expirationDate"):
            try:
                expires_initial[c["name"]] = int(float(c["expirationDate"]))
            except (TypeError, ValueError):
                pass
    cookies, expires = _clean_auth_cookies(raw_cookies, expires_initial)
    initial = dict(cookies)
    proxies = _requests_proxies(sealed.get("proxy"))
    headers = {
        "User-Agent": sealed.get("user_agent") or UA_DEFAULT,
        "Origin": SITE,
        "Referer": THREAD_URL,
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }

    one_tap_renewed = False
    one_tap_attempted = False

    def try_one_tap(reason: str) -> None:
        nonlocal cookies, expires, one_tap_renewed, one_tap_attempted
        one_tap_attempted = True
        try:
            ot = _renew_one_tap(cookies, expires, proxy=sealed.get("proxy"), timeout=timeout)
            cookies, expires = ot["cookies"], ot["cookies_exp"]
            one_tap_renewed = True
        except MuseAuthError as exc:
            # Token de uso único já consumido/inválido: não insistir para sempre.
            cookies.pop(ONE_TAP_COOKIE, None)
            expires.pop(ONE_TAP_COOKIE, None)
            if not cookies.get("hatch_sess"):
                raise MuseAuthError(f"{reason}; One-Tap: {exc}") from None
        except Exception:
            if not cookies.get("hatch_sess"):
                raise

    if allow_one_tap and _needs_one_tap_renewal(cookies, expires):
        try:
            try_one_tap("renovação antecipada")
        except MuseAuthError:
            raise
        except Exception:
            pass

    def fetch_session():
        hdr = dict(headers)
        hdr["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
        try:
            return hdr, requests.get(
                SITE + "/api/session", headers=hdr,
                timeout=timeout, allow_redirects=False, proxies=proxies,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"/api/session falhou ({type(exc).__name__})") from None

    try:
        sess_headers, r = fetch_session()
    except RuntimeError:
        raise
    if r.status_code == 401 and allow_one_tap and not one_tap_attempted and cookies.get(ONE_TAP_COOKIE):
        try:
            try_one_tap("401 no /api/session")
        except MuseAuthError:
            pass
        else:
            sess_headers, r = fetch_session()
    if r.status_code == 401:
        raise MuseAuthError("sessão inválida (HTTP 401); reimporte os cookies")
    if r.status_code == 403:
        raise RuntimeError("/api/session HTTP 403 (bloqueio regional/anti-bot; sessão não confirmada)")
    if r.status_code != 200:
        raise RuntimeError(f"/api/session HTTP {r.status_code}")

    _harvest(r, cookies, expires)
    try:
        sj = r.json()
    except ValueError:
        raise RuntimeError("/api/session retornou resposta não-JSON") from None
    if not isinstance(sj, dict):
        raise RuntimeError("/api/session retornou JSON inesperado")

    status = sj.get("status")
    vm_id = sj.get("vm_id")
    vm_state = sj.get("vm_state")
    wake_requested = False

    if status != "assigned":
        changed = one_tap_renewed or cookies != initial
        return {
            "ok": False,
            "status": status,
            "vm_id": vm_id,
            "vm_state": vm_state,
            "one_tap_renewed": one_tap_renewed,
            "cookies": cookies,
            "cookies_exp": expires,
            "changed": changed,
        }

    if wake_vm and vm_id and vm_state != "DISABLED":
        sess_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
        try:
            rw = requests.post(
                SITE + "/api/hatch/vm/wake",
                headers=sess_headers,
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
            _harvest(rw, cookies, expires)
            if wake_requested:
                # HTTP 200 só confirma o pedido; uma nova consulta confirma o estado.
                try:
                    sess_headers["Cookie"] = "; ".join(
                        f"{k}={v}" for k, v in cookies.items() if v
                    )
                    rv = requests.get(
                        SITE + "/api/session", headers=sess_headers,
                        timeout=min(timeout, 10), allow_redirects=False, proxies=proxies,
                    )
                    _harvest(rv, cookies, expires)
                    if rv.status_code == 200:
                        vj = rv.json()
                        if isinstance(vj, dict) and vj.get("status") == "assigned":
                            vm_state = vj.get("vm_state") or vm_state
                except Exception:  # noqa: BLE001
                    pass
        except requests.RequestException:
            pass

    cookies, expires = _clean_auth_cookies(cookies, expires)
    changed = one_tap_renewed or cookies != initial
    return {
        "ok": status == "assigned",
        "status": status,
        "vm_id": vm_id,
        "vm_state": vm_state,
        "wake_requested": wake_requested,
        "one_tap_renewed": one_tap_renewed,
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
  const list = []; const seenEl = new Set(); const seenSrc = new Set();
  const abs = (u) => {
    if (!u) return '';
    try { return new URL(u, location.href).href; } catch (e) { return String(u); }
  };
  const label = (el) => ((el && (el.getAttribute('aria-label') || el.innerText)) || '')
    .trim().replace(/\s+/g, ' ').slice(0, 120);
  // Só vale mídia depois da última mensagem do usuário (ignora intro/mascote).
  const bolhas = [...document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]')];
  let ultimaUsuario = null;
  bolhas.forEach((b) => {
    if (/chat-user-bubble/.test(b.className || '')) ultimaUsuario = b;
  });
  const depoisDoUsuario = (el) => {
    if (!ultimaUsuario) return true;
    return !!(ultimaUsuario.compareDocumentPosition(el)
      & Node.DOCUMENT_POSITION_FOLLOWING);
  };
  const collect = (el, tid) => {
    if (!el || seenEl.has(el)) return;
    seenEl.add(el);
    if (!depoisDoUsuario(el)) return;
    // Painel de status, avatar, menus e cartões de documento não são resultado.
    if (el.closest('form, [class*=chat-user-bubble], [class*="group/msg"],'
      + ' [class*="hatch-status-panel"], [class*="hatch-muse-charm"],'
      + ' [data-hatch-media-owner="avatar-layer"], aside, nav, [role="navigation"],'
      + ' [data-testid*=presentation-file]')) return;
    if (/presentation-file/.test(tid || '')) return;
    const vids = [...el.querySelectorAll('video')];
    if (el.tagName === 'VIDEO') vids.unshift(el);
    const imgs = [...el.querySelectorAll('img')];
    if (el.tagName === 'IMG') imgs.unshift(el);
    const fontes = [];
    vids.forEach((v) => {
      [v.currentSrc, v.src, v.getAttribute('data-src')].filter(Boolean)
        .forEach((u) => fontes.push(abs(u)));
      v.querySelectorAll('source').forEach((s) => {
        const u = s.src || s.getAttribute('src');
        if (u) fontes.push(abs(u));
      });
    });
    const vSrc = fontes.find((u) => u && !u.startsWith('blob:')) || fontes.find(Boolean) || '';
    const poster = vids.map((v) => abs(v.poster)).find(Boolean) || '';
    const iSrc = imgs.map((i) => abs(i.currentSrc || i.src))
      .find((s) => s && !/avatar|emoji/i.test(s)) || '';
    const wrap = el.querySelector('[data-hatch-video-wrapper]');
    const wrapper = !!wrap;
    const dica = ((tid || '') + ' ' + (el.className || '') + ' '
      + (el.getAttribute('aria-label') || '') + ' '
      + (wrap ? (wrap.getAttribute('aria-label') || '') : '')).toLowerCase();
    const links = [...el.querySelectorAll('a[href]')].map((a) => ({
      href: abs(a.href), download: a.hasAttribute('download'), text: label(a),
    })).filter((l) => /\.(mp4|webm|mov|m3u8)(\?|$)/i.test(l.href)
      || l.download || /download|baixar|save/i.test(l.text)).slice(0, 8);
    const buttons = [...el.querySelectorAll('button,[role=button]')].map((b) => ({
      label: label(b), testid: b.getAttribute('data-testid') || '',
    })).filter((b) => /download|baixar|save|play|assistir|open|abrir|expand|fullscreen|tela cheia/i
      .test(b.label + ' ' + b.testid)).slice(0, 8);
    const isVideo = vids.length > 0 || wrapper || /video|reel|movie|player/.test(dica)
      || links.some((l) => /\.(mp4|webm|mov)/i.test(l.href));
    const primary = vSrc || iSrc || poster || (links[0] && links[0].href) || '';
    const isPresentation = (tid || '').indexOf('hatch-chat-attachment-presentation-') === 0;
    if (!primary && !isPresentation) return;
    if (primary && seenSrc.has(primary) && seenEl.has(el)) return;
    if (primary && seenSrc.has(primary)) return;
    if (primary) seenSrc.add(primary);
    const midia = (isVideo ? (vids[0] || imgs[0]) : (imgs[0] || vids[0])) || null;
    list.push({
      tid: tid || el.getAttribute('data-testid') || (isVideo ? 'video' : 'image'),
      testid: el.getAttribute('data-testid') || '',
      hasVideo: vids.length > 0, hasImg: imgs.length > 0,
      src: primary, vSrc, iSrc, poster, intent: dica,
      videoWrapper: wrapper,
      videoReady: wrap ? (wrap.getAttribute('data-hatch-video-ready') || '') : '',
      kind: vSrc ? 'video' : (links.length ? 'link' : 'preview'),
      w: midia ? (midia.videoWidth || midia.naturalWidth || 0) : 0,
      h: midia ? (midia.videoHeight || midia.naturalHeight || 0) : 0,
      links, buttons, videoCount: vids.length,
    });
  };
  document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]')
    .forEach((a) => collect(a, a.getAttribute('data-testid')));
  document.querySelectorAll('div[class*="hatch-agent-bubble-bg"] video, div[class*="hatch-agent-bubble-bg"] img')
    .forEach((m) => {
      const s = m.currentSrc || m.src || '';
      if (s && !/avatar|emoji/i.test(s)) {
        collect(m.closest('[data-testid^="hatch-chat-attachment-presentation-"]')
          || m.closest('div[class*="hatch-agent-bubble-bg"]') || m.parentElement, 'agent-media');
      }
    });
  document.querySelectorAll('div[class*="hatch-agent-bubble-bg"] a[href]').forEach((a) => {
    if (/\.(mp4|webm|mov)(\?|$)/i.test(a.href) || a.hasAttribute('download')) {
      collect(a.closest('[data-testid^="hatch-chat-attachment-presentation-"]')
        || a.closest('div[class*="hatch-agent-bubble-bg"]') || a.parentElement, 'agent-link');
    }
  });
  document.querySelectorAll('video').forEach((v) => {
    const box = v.closest('[data-testid^="hatch-chat-attachment-presentation-"],'
      + ' div[class*="hatch-agent-bubble-bg"]');
    if (box) collect(box, 'page-video');
  });
  return JSON.stringify(list);
}"""

_COMPOSER_ROOTS_JS = r"""
  function __composerRoots() {
    const ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
    const legacy = ov ? (ov.closest('form') || ov.parentElement.parentElement.parentElement) : null;
    if (legacy) return [legacy];
    const ta = document.querySelector('textarea');
    if (!ta) return [];
    const form = ta.closest('form');
    if (form) return [form];
    const out = []; let el = ta.parentElement;
    for (let i = 0; i < 4 && el && el !== document.body; i++) {
      out.push(el); el = el.parentElement;
    }
    return out;
  }
"""

_ATTACHED_COUNT_JS = r"""() => {
  """ + _COMPOSER_ROOTS_JS + r"""
  const rx = /remove\s*attachment|remover\s*anexo|excluir\s*anexo|移除附件|删除附件/i;
  const bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
  for (const r of __composerRoots()) {
    const n = [...r.querySelectorAll('button[aria-label]')].filter((b) =>
      rx.test(b.getAttribute('aria-label') || '') && !b.closest(bubble)).length;
    if (n) return n;
  }
  return 0;
}"""

_CLEAR_ATTACHMENTS_JS = r"""() => {
  """ + _COMPOSER_ROOTS_JS + r"""
  const rx = /remove\s*attachment|remover\s*anexo|excluir\s*anexo|移除附件|删除附件/i;
  const bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
  const roots = __composerRoots();
  const scope = roots.length ? roots : [document];
  const btns = [];
  for (const r of scope) {
    for (const b of r.querySelectorAll('button[aria-label]')) {
      if (rx.test(b.getAttribute('aria-label') || '') && !b.closest(bubble)) btns.push(b);
    }
  }
  btns.forEach((b) => b.click());
  return btns.length;
}"""

_COMPOSER_ALERT_JS = r"""() => {
  """ + _COMPOSER_ROOTS_JS + r"""
  const rx = /too\s+large\s+to\s+attach|too\s+large\s*\(\d+\s*MP\)|failed\s+to\s+attach|file\s+size\s+is\s+limited|video\s+size\s+is\s+limited|couldn['’]t\s+(?:upload|attach)|unsupported\s+file\s+type|图片过大|文件过大|无法附加/i;
  const bubble = '[class*=chat-user-bubble], [class*="group/msg"], [class*=hatch-chat-groupable-bubble]';
  const scopes = [];
  for (const r of __composerRoots()) {
    scopes.push(r);
    if (r.parentElement && r.parentElement !== document.body) scopes.push(r.parentElement);
  }
  for (const sc of scopes) {
    for (const el of sc.querySelectorAll('[role="alert"], [role="status"], p, span, div')) {
      if (el.closest(bubble) || (el.children && el.children.length > 3)) continue;
      const t = (el.innerText || el.textContent || '').trim();
      if (t && t.length <= 240 && rx.test(t)) return t;
    }
  }
  return '';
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

_DIAG_JS = r"""() => {
  const limpo = (s, n) => String(s || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const abs = (u) => { if (!u) return ''; try { return new URL(u, location.href).href; } catch (e) { return String(u); } };
  const videos = [...document.querySelectorAll('video')].slice(-30).map((v) => ({
    src: abs(v.currentSrc || v.src || ''), poster: abs(v.poster || ''),
    sources: [...v.querySelectorAll('source')].map((s) => abs(s.src)).filter(Boolean),
    w: v.videoWidth || 0, h: v.videoHeight || 0, ready: v.readyState || 0,
    paused: !!v.paused, testid: v.getAttribute('data-testid') || '',
    classe: limpo(v.className, 160),
  }));
  const imagens = [...document.querySelectorAll('img')]
    .filter((i) => !/avatar|emoji/i.test(i.currentSrc || i.src || ''))
    .slice(-40).map((i) => ({
      src: abs(i.currentSrc || i.src || ''), w: i.naturalWidth || 0, h: i.naturalHeight || 0,
      testid: i.getAttribute('data-testid') || '', classe: limpo(i.className, 120),
    }));
  const links = [...document.querySelectorAll('a[href]')].map((a) => ({
    href: abs(a.href), download: a.hasAttribute('download'), texto: limpo(a.innerText, 100),
  })).filter((l) => /\.(mp4|webm|mov|m3u8)(\?|$)/i.test(l.href)
    || l.download || /download|baixar|save/i.test(l.texto)).slice(-30);
  const botoes = [...document.querySelectorAll('button,[role=button]')].map((b) => ({
    label: limpo(b.getAttribute('aria-label') || b.innerText, 100),
    testid: b.getAttribute('data-testid') || '',
  })).filter((b) => /download|baixar|save|play|assistir|open|abrir|expand|fullscreen/i
    .test(b.label + ' ' + b.testid)).slice(-40);
  const dialogos = [...document.querySelectorAll('[role=dialog],[aria-modal=true]')]
    .slice(-3).map((d) => limpo(d.innerText, 2000));
  const recursos = performance.getEntriesByType('resource')
    .map((e) => e.name || '').filter((u) => /\.(mp4|webm|mov|m3u8)(\?|$)/i.test(u)).slice(-40);
  const bolhas = [...document.querySelectorAll('div[class*="hatch-agent-bubble-bg"]')]
    .slice(-3).map((b) => limpo(b.innerText, 2000));
  return JSON.stringify({
    url: location.href, title: document.title,
    videos, imagens, links, botoes, dialogos, recursos, bolhas,
    corpo: limpo(document.body ? document.body.innerText : '', 2000),
  });
}"""

_OPEN_VIDEO_JS = r"""(arg) => {
  const { tid, src } = arg || {};
  const caixas = [...document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]')];
  let box = tid ? caixas.find((b) => b.getAttribute('data-testid') === tid) : null;
  if (!box && src) {
    box = caixas.find((b) => [...b.querySelectorAll('video,img')]
      .some((m) => (m.currentSrc || m.src || '') === src));
  }
  if (!box) box = caixas[caixas.length - 1] || null;
  if (!box) return 'no-box';
  const midia = box.querySelector('video,img');
  const alvo = (midia && (midia.closest('button,[role=button]') || midia))
    || box.querySelector('button,[role=button]');
  if (!alvo) return 'no-click';
  try { alvo.click(); return 'clicked'; } catch (e) { return 'erro:' + e; }
}"""

_VIEWER_MEDIA_JS = r"""() => {
  const abs = (u) => { if (!u) return ''; try { return new URL(u, location.href).href; } catch (e) { return String(u); } };
  const videos = [...document.querySelectorAll('video')]
    .filter((v) => !v.closest('[class*="hatch-status-panel"],'
      + ' [data-hatch-media-owner="avatar-layer"], aside'))
    .map((v) => ({
      src: abs(v.currentSrc || v.src || ''),
      sources: [...v.querySelectorAll('source')].map((s) => abs(s.src)).filter(Boolean),
      poster: abs(v.poster || ''), w: v.videoWidth || 0, h: v.videoHeight || 0,
      ready: v.readyState || 0,
      dialogo: !!v.closest('[role=dialog],[aria-modal=true]'),
    }));
  const links = [...document.querySelectorAll('a[href]')].map((a) => ({
    href: abs(a.href), download: a.hasAttribute('download'),
    texto: (a.innerText || '').trim().slice(0, 100),
  })).filter((l) => /\.(mp4|webm|mov)(\?|$)/i.test(l.href) || l.download);
  const botoes = [...document.querySelectorAll('button,[role=button]')].map((b) => ({
    label: (b.getAttribute('aria-label') || b.innerText || '').trim().slice(0, 100),
    testid: b.getAttribute('data-testid') || '',
  })).filter((b) => /download|baixar|save/i.test(b.label + ' ' + b.testid));
  return JSON.stringify({ videos, links, botoes });
}"""

_PRE_VIEWER_IMGS_JS = r"""() => JSON.stringify([...document.querySelectorAll('img')]
  .map((m) => m.currentSrc || m.src || '').filter(Boolean))"""

_VIEWER_IMG_JS = r"""(arg) => {
  const src = arg.src, minW = arg.minW, stale = arg.stale || [];
  let best = null;
  document.querySelectorAll('img').forEach((m) => {
    const s = m.currentSrc || m.src || '';
    if (!s || s === src || stale.includes(s) || !m.complete || !(m.naturalWidth > minW)) return;
    // Só a imagem nova do viewer (não preview do usuário nem thumbnail do chat).
    if (!m.closest('[role=dialog],[aria-modal=true],[data-hatch-media-lightbox]')) return;
    if (m.closest('form,[class*=chat-user-bubble],[class*="group/msg"],[data-testid^="hatch-chat-attachment-presentation-"]')) return;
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

_CLOSE_VIEWER_BTN_JS = r"""() => {
  const d = document.querySelector('[role=dialog],[aria-modal=true]');
  if (!d) return 'none';
  const b = d.querySelector('button[aria-label="Close" i],button[aria-label*="close" i],button[aria-label*="关闭"]');
  if (!b) return 'no-button';
  b.click();
  return 'clicked';
}"""

_DIALOG_VIDEO_SRCS_JS = r"""() => JSON.stringify([...document.querySelectorAll('[role=dialog] video,[aria-modal=true] video')]
  .map((v) => {
    const s = v.querySelector('source');
    return v.currentSrc || v.src || (s && (s.src || s.getAttribute('src'))) || '';
  }).filter(Boolean))"""

_VIEWER_VIDEO_JS = r"""(arg) => {
  const stale = arg.stale || [];
  let best = null;
  document.querySelectorAll('video').forEach((v) => {
    const sEl = v.querySelector('source');
    const s = v.currentSrc || v.src || (sEl && (sEl.src || sEl.getAttribute('src'))) || '';
    if (!s || stale.includes(s)) return;
    if (!v.closest('[role=dialog],[aria-modal=true]')) return;
    if (!(v.videoWidth > 0) || !(v.videoHeight > 0)) return;
    if (!(v.duration > 0) || !isFinite(v.duration)) return;
    const area = v.videoWidth * v.videoHeight;
    if (!best || area > best.area) best = { src: s, w: v.videoWidth, h: v.videoHeight, area, dur: v.duration };
  });
  return JSON.stringify(best);
}"""

_VIEWER_VIDEO_FALLBACK_JS = r"""(arg) => {
  const stale = arg.stale || [];
  const poster = arg.poster || '';
  let found = null;
  document.querySelectorAll('[role=dialog] video,[aria-modal=true] video').forEach((v) => {
    const sEl = v.querySelector('source');
    const s = v.currentSrc || v.src || (sEl && (sEl.src || sEl.getAttribute('src'))) || '';
    if (!s || s === poster || stale.includes(s)) return;
    if (!found) found = { src: s, w: v.videoWidth || 0, h: v.videoHeight || 0 };
  });
  return JSON.stringify(found);
}"""

_BUILTIN_OPTION_JS = r"""() => {
  const bs = [...document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]')]
    .filter((b) => /hatch-agent-bubble-bg/.test(b.className || ''));
  if (!bs.length) return '';
  const last = bs[bs.length - 1];
  const txt = (e) => (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim();
  const cands = [...last.querySelectorAll('button,a,[role="button"],[role="option"],[role="menuitem"],[tabindex]')];
  const hits = cands.filter((e) => {
    const t = txt(e);
    if (!t || t.length > 160) return false;
    if (!e.getClientRects().length) return false;
    if (/MuseGate|não conect|nao conect|não use|sem usar|待生成清单|拒绝|不要用|不用内置|额度恢复|耗尽|用完/i.test(t)) return false;
    return /内置|intern[oa]|canal\s+(?:padrão|interno)|built[-\s]?in/i.test(t);
  });
  const best = hits.filter((e) => !hits.some((o) => o !== e && e.contains(o)))[0];
  if (!best) return '';
  if (best.disabled || best.getAttribute('aria-disabled') === 'true') return 'disabled';
  const r = best.getBoundingClientRect();
  best.click();
  return JSON.stringify({ t: txt(best), x: r.left + r.width / 2, y: r.top + r.height / 2 });
}"""

_ACTIVITY_JS = r"""() => {
  const bs = [...document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]')]
    .filter((b) => /hatch-agent-bubble-bg/.test(b.className || ''));
  const lastTxt = bs.length ? (bs[bs.length - 1].innerText || '') : '';
  const stop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
    || document.querySelector('button[aria-label*="Stop" i]')
    || document.querySelector('button[aria-label*="停止"]')
    || document.querySelector('button[aria-label*="Parar" i]')
    || document.querySelector('button[aria-label*="Interromper" i]'));
  return JSON.stringify({ cnt: bs.length, len: lastTxt.length, stop });
}"""

_REFUSAL_PATTERNS = (
    "não consegui gerar", "nao consegui gerar", "não foi possível gerar",
    "nao foi possivel gerar", "não posso gerar", "nao posso gerar",
    "não consigo gerar", "nao consigo gerar", "não posso criar imagens",
    "i can't generate", "i cannot generate", "unable to generate",
    "couldn't generate", "could not generate",
    "não foi possível gerar o vídeo", "nao foi possivel gerar o video",
    "erro ao gerar o vídeo", "erro ao gerar o video",
    "falha ao gerar o vídeo", "falha ao gerar o video",
    "vídeo não foi gerado", "video nao foi gerado",
    "video generation failed", "failed to generate video",
    "could not generate video", "couldn't generate video",
    "video generation is not available", "video generation isn't available",
    "video generation is unavailable", "video service is temporarily unavailable",
)

# Padrões do estado atual do muse.ai (Muse Video 2 / Image 2).
# Textos de cota, progresso e "já está pronto" não são recusa: o anexo costuma
# chegar alguns segundos depois da bolha de texto.
_MEDIA_COMPLETION_CLAIM_RE = re.compile(
    r"\.(?:webp|png|jpe?g|mp4|webm)|imagine_media|deliverable|"
    r"generated\s+.*image|verified\s+generated|artifact|"
    r"\b(?:video|clip|image|picture|animation)\b[^.\n]{0,60}"
    r"\b(?:generated|created|rendered|completed|ready)\b|"
    r"(?:vídeo|video|imagem|imagem gerada|clipe)[^.!?\n]{0,48}"
    r"(?:gerad[oa]|pront[oa]|criad[oa]|concluíd[oa]|finalizad[oa])|"
    r"(?:^|[.!?\n\s])(?:ficou pronto|ficou pronta|está pronto|está pronta|"
    r"tá pronto|tá pronta|prontinho|prontinha|aqui está|segue (?:o|a))\b|"
    r"(?:^|[.!?\n])\s*(?:pronto|pronta|concluído|concluída|finalizado|finalizada)"
    r"(?:[.!?:,\s]|$)",
    re.I,
)

_MEDIA_PROGRESS_RE = re.compile(
    r"(?:vou|irei|estou|estamos|começando|comecei|iniciando|iniciei|gerando|"
    r"criando|preparando|renderizando)[^.!?\n]{0,50}"
    r"(?:gerar|criar|preparar|renderizar|produzir)\b|"
    r"(?:geração|renderização|criação|produção)[^.!?\n]{0,24}"
    r"(?:iniciad[ao]|em andamento|em progresso|em fila|enfileirad[ao])|"
    r"(?:vou|irei|estou)[^.!?\n]{0,30}(?:gerando|gerar|criar|preparando)|"
    r"\b(?:generating|rendering|creating|working on|queued|in progress)\b|"
    r"\b(?:video|image|clip|picture)\b[^.\n]{0,30}"
    r"\b(?:saved|stored|attached|has started|is underway|has been saved)\b|"
    r"(?:assim que|quando|depois que)[^.!?\n]{0,40}(?:ficar pronto|terminar|"
    r"concluir|finalizar|estiver pronto)[^.!?\n]{0,30}(?:envio|mando|entrego|"
    r"te mostro|compartilho|aviso)|"
    r"(?:vou|irei)[^.!?\n]{0,40}(?:te enviar|te mandar|enviar|mandar|entregar|mostrar)"
    r"[^.!?\n]{0,30}(?:pronto|aqui|em seguida|depois|assim que)",
    re.I,
)

_MEDIA_PROGRESS_BLOCK_RE = re.compile(
    r"quota|credits?\b|limit\s+reached|not\s+allowed|not\s+supported|\bpolicy\b|"
    r"refus\w*|scheduled\s+task|this message couldn['’]t be displayed|"
    r"message formatting couldn['’]t load|\bregion\b|\bcountry\b|\bsorry\b|"
    r"\bunable\b|\bcannot\b|\bfailed\b|[?？]|"
    r"配额|额度|限额|积分|上限|不支持|不允许|未获授权|拒绝|抱歉|违规|政策|"
    r"安全|地区|国家|无法|不能|未能|提示词|脚本|清单|计划|定时任务|自动重试",
    re.I,
)

_MEDIA_QUOTA_WEEKLY_RE = re.compile(
    r"\bvideo_weekly_budget_exhausted\b|"
    r"\b(?:(?:video|media|generation)\s+)?limit\s+for\s+(?:the\s+)?(?:past|last|rolling)\s*7\s*days?\s+"
    r"(?:(?:is|has\s+been)\s+)?(?:exhausted|reached|exceeded|used\s+up|depleted)\b|"
    r"\b(?:you(?:['’]ve| have)?|we(?:['’]ve| have)?)\s+(?:already\s+)?(?:reached|exceeded|used up)\s+"
    r"(?:your |the |our )?(?:weekly|7[- ]day) (?:video|media)(?: generation)? (?:limit|quota)\b|"
    r"\b(?:weekly|7[- ]day) (?:video|media)(?: generation)? (?:limit|quota)\s+"
    r"(?:(?:is|has been)\s+)?(?:exhausted|reached|exceeded|used up|depleted)\b",
    re.I,
)

_MEDIA_QUOTA_RE = re.compile(
    r"(?:(?:video|media|generation|image)\s+)?limit\s+for\s+(?:the\s+)?(?:past|last|rolling)\s*"
    r"(?:24[\s-]*h(?:ours?)?|7\s*days?)\s*(?:is\s+|has\s+been\s*)?"
    r"(?:exhausted|exceeded|reached|depleted|used\s*up)|"
    r"\b(?:video|media|image)_(?:daily|weekly|rolling)_budget_exhausted\b|"
    r"\bout\s+of\s*(?:credits?|quota)\b|\btoken limit (?:reached|exceeded)\b|"
    r"(?:rolling\s*(?:24[\s-]*h(?:our)?|7[\s-]*days?)|past\s*7\s*days?|last\s*7\s*days?|"
    r"daily|weekly|24[\s-]*h(?:our)?|7[\s-]*days?)\s*(?:video\s*)?(?:quota|limit|allowance|credits?)"
    r"\s*(?:is\s*|has\s*been\s*)?(?:exhausted|reached|used\s*up|exceeded|depleted)|"
    r"(?:quota|allowance|credits?)\s*(?:for\s+(?:the\s+)?(?:past|last|rolling)\s*"
    r"(?:24[\s-]*h(?:ours?)?|7\s*days?)\s*)?(?:is\s*|has\s*been\s*)?"
    r"(?:exhausted|exceeded|reached|depleted|used\s*up)|"
    r"(?:quota|limite)[^.!?\n]{0,40}"
    r"(?:esgotad[ao]|atingid[ao]|excedid[ao]|usad[ao]|zerad[ao])|"
    r"você (?:já )?(?:atingiu|alcançou|esgotou|usou)[^.!?\n]{0,40}"
    r"(?:limite|quota|cota)|"
    r"(?:atingiu|alcançou|esgotou|excedeu)[^.!?\n]{0,40}(?:limite|quota|cota)[^.!?\n]{0,30}"
    r"(?:vídeo|imagem|diári[ao]|semanal|7 dias|24 horas)?|"
    r"[^.!?\n]{0,40}(?:vídeo|imagem|mídia)[^.!?\n]{0,20}"
    r"(?:limite|quota|cota)[^.!?\n]{0,20}(?:esgotad|atingid|excedid|usad)|"
    r"(?:sem|acabou|zerou)[^.!?\n]{0,12}(?:quota|créditos|creditos)",
    re.I,
)

_MEDIA_NEGATED_RE = re.compile(
    r"[?？]\s*$|(?:gerar|gerando|escrever|criar)\s+(?:o\s+)?(?:prompt|roteiro|plano|lista|título)|"
    r"\b(?:generating|creating)\s+(?:(?:a|the|your|video|image)\s+){0,3}"
    r"(?:prompt|script|plan|outline)\b|"
    r"(?:scheduled\s+task|this message couldn['’]t be displayed|message formatting couldn['’]t load)|"
    r"(?:não|nao)\s+(?:é|foi|está|esta)\s+(?:possível|permitido|suportado)|"
    r"(?:não|nao)\s+(?:consegui|consigo|posso|fui|deu|deu para|foi possível)\b|"
    r"(?:not|never)\s+(?:generated|created|completed|ready)\b|"
    r"\b(?:failed|cannot|can['’]?t|could not|couldn['’]?t|unable to)\b"
    r"[^.\n]{0,60}\b(?:generat(?:e|ed|ing)|creat(?:e|ed|ing)|render|provide|video|image)\b",
    re.I,
)

_MEDIA_FUTURE_RE = re.compile(
    r"\b(?:when|once|after|until)\s+(?:it(?:'s|’s|\s+is)?\s+)?(?:done|complete|completed|finished|ready)\b|"
    r"(?:geração|produção|criação)[^.!?\n]{0,16}(?:concluíd[ao]|finalizad[ao]|terminad[ao])|"
    r"(?:assim que|logo que|quando|depois que|enquanto|até que)[^.!?\n]{0,40}"
    r"(?:pronto|pronta|conclu[íi]d[ao]|finalizad[ao]|termin(?:ar|ad[ao])|ficar pronto)|"
    r"(?:vou|irei|vamos)[^.!?\n]{0,30}(?:gerar|criar|preparar|produzir|renderizar)",
    re.I,
)

_MEDIA_SERVICE_BUSY_RE = re.compile(
    r"(?:\b50[234]\b|sobrecarregad[ao]|sobrecarga|ocupad[ao]|"
    r"(?:serviço|servico|servidor|backend)[^.!?\n]{0,24}(?:temporariamente\s+)?"
    r"(?:indisponível|indisponivel|fora do ar|ocupad[ao]|com erro)|"
    r"temporariamente indisponível|temporariamente indisponivel|"
    r"\boverload(?:ed)?\b|\btemporarily unavailable\b|\bservice unavailable\b|"
    r"\b(?:service|server|backend)\b[^.\n]{0,40}\b(?:unavailable|down|busy|error|failed)\b)",
    re.I,
)

_MEDIA_SERVICE_BUSY_EXCLUDE_RE = re.compile(
    r"país|pais|região|regiao|country|region|violação|violacao|política|politica|"
    r"policy|segurança|seguranca|safety|não permitido|nao permitido|not allowed|"
    r"quota|créditos?|creditos?|limite|limit reached",
    re.I,
)

_MEDIA_VIEWER_MAX_FAILURES = 4


def _clean_model_text(text: str, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def _media_quota_exhausted(text: str) -> bool:
    clean = _clean_model_text(text, 2000)
    if not clean or clean.endswith(("?", "？")):
        return False
    if re.search(
        r"(?:ainda não|ainda nao|não|nao)\s+(?:atingiu|esgotou|excedeu|usou)|"
        r"(?:reinicia|renova|restante|disponível|disponivel|renovad[ao]|reiniciad[ao])|"
        r"\b(?:not|never|haven['’]t|hasn['’]t)\s+(?:yet\s+)?(?:reached|exhausted|exceeded|used up)\b|"
        r"\b(?:limit|quota)\s+(?:has\s+)?(?:reset|recovered|been restored)\b",
        clean, re.I,
    ):
        return False
    return bool(_MEDIA_QUOTA_WEEKLY_RE.search(clean) or _MEDIA_QUOTA_RE.search(clean))


def _media_progress_pending(text: str) -> bool:
    clean = _clean_model_text(text, 2000)
    if not clean:
        return False
    if text and text.strip().startswith("{"):
        return False
    probe = re.sub(r"(?:conforme|segundo)\s+(?:o\s+)?(?:roteiro|plano|script)", "conforme pedido", clean, flags=re.I)
    if _MEDIA_PROGRESS_BLOCK_RE.search(probe):
        return False
    return bool(_MEDIA_PROGRESS_RE.search(probe))


def _media_completion_claim(text: str) -> bool:
    if not text or _media_quota_exhausted(text) or _media_service_busy(text):
        return False
    if _MEDIA_NEGATED_RE.search(text):
        return False
    stripped = _MEDIA_FUTURE_RE.sub("", text)
    return bool(_MEDIA_COMPLETION_CLAIM_RE.search(stripped))


def _media_status_pending(text: str) -> bool:
    if not text or _media_quota_exhausted(text) or _media_service_busy(text):
        return False
    if _MEDIA_NEGATED_RE.search(text):
        return False
    return _media_progress_pending(text) or _media_completion_claim(text)


def _media_service_busy(text: str) -> bool:
    clean = _clean_model_text(text, 2000)
    if not clean or _MEDIA_SERVICE_BUSY_EXCLUDE_RE.search(clean):
        return False
    return bool(_MEDIA_SERVICE_BUSY_RE.search(clean))


def _media_refusal_text(text: str, expect: str) -> str:
    if not text:
        return ""
    patterns = [
        r"^(?:não gerou|nao gerou|não foi gerado|nao foi gerado|vídeo não foi gerado|"
        r"video nao foi gerado|falha ao gerar|erro ao gerar)[^\n]{0,260}",
    ] if expect == "video" else [
        r"^(?:não gerou|nao gerou|não foi gerada|nao foi gerada|imagem não foi gerada|"
        r"imagem nao foi gerada|falha ao gerar|erro ao gerar)[^\n]{0,260}",
    ]
    for line in reversed((text or "").splitlines()):
        clean = _clean_model_text(line, 240)
        if not clean:
            continue
        low = clean.lower()
        if any(p in low for p in _REFUSAL_PATTERNS):
            return clean
        if any(re.search(pattern, clean, re.I) for pattern in patterns):
            return clean
    # fallback: patterns can span text without newline markers
    for p in _REFUSAL_PATTERNS:
        if p in (text or "").lower():
            return _clean_model_text(text, 240)
    return ""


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


# --------------------------------------------------------------------------
# Confirmação de envio (prompts longos / bolha recolhida)
# --------------------------------------------------------------------------
# Adaptado da contribuição de primocassiano na PR #2 (ver CREDITS.md):
# prompts longos (por exemplo, catálogos de ferramentas) podem ter a bolha
# do usuário re-renderizada ou cortada pelo Muse, então a confirmação não
# pode depender só do começo literal do texto. O diagnóstico abaixo nunca
# inclui o conteúdo do prompt nem da resposta.
_LONG_PROMPT_CHARS = 200


def _norm_text(text: str | None) -> str:
    return " ".join((text or "").split())


def _loose_text(text: str | None) -> str:
    """Só letras/dígitos, sem caixa: ignora markdown, aspas e pontuação."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text or "")).casefold()


def send_evidence(prompt: str, data: dict[str, Any], base: dict[str, Any] | None = None,
                  base_users: int = 0) -> str | None:
    """Devolve a evidência que confirma o envio, ou None.

    `data` é o poll atual; `base`, o poll de antes de preencher o composer.
    Composer vazio sozinho nunca confirma — é preciso nova bolha/atividade.
    """
    if not data:
        return None
    base = base or {}
    users = int(data.get("users") or 0)
    last_user = _norm_text(data.get("last_user_txt"))
    found = bool(data.get("composer_found")) and "composer_found" in data
    empty = bool(data.get("composer_empty")) if "composer_empty" in data else False

    # 1) Evidência literal original: composer vazio + nova bolha com o início do prompt.
    signature = _norm_text(prompt)[:40]
    if found and empty and users > base_users and signature and signature in last_user:
        return "literal"
    if not (found and empty):
        return None
    grew = users > max(base_users, int(base.get("users") or 0))

    # 2) Mesmo texto normalizado de outro jeito (ou bolha cortada).
    if grew:
        lp, lb = _loose_text(prompt), _loose_text(last_user)
        if len(lp) >= 8 and len(lb) >= 8 and (lp[:24] in lb or lp.startswith(lb[:24])):
            return "normalizado"

    # 3) Prompt longo: confirmação estrutural pela bolha do usuário ou do agente.
    if len(_norm_text(prompt)) >= _LONG_PROMPT_CHARS:
        if grew and last_user:
            return "estrutural-usuario"
        cnt = int(data.get("cnt") or 0)
        base_cnt = int(base.get("cnt") or 0)
        txt = (data.get("txt") or "").strip()
        base_txt = (base.get("txt") or "").strip()
        if cnt > base_cnt:
            return "estrutural-agente"
        if data.get("stop") and txt and txt != base_txt:
            return "estrutural-agente"
    return None


def send_diag(data: dict[str, Any], base: dict[str, Any] | None = None) -> str:
    """Resumo seguro para erro/log: só contadores e booleanos, sem texto do usuário."""
    base = base or {}
    return (
        f"composer_found={bool(data.get('composer_found'))} "
        f"composer_empty={bool(data.get('composer_empty'))} "
        f"composer_len={int(data.get('composer_len') or 0)} "
        f"users={int(data.get('users') or 0)}/{int(base.get('users') or 0)} "
        f"agents={int(data.get('cnt') or 0)}/{int(base.get('cnt') or 0)} "
        f"bubbles={int(data.get('bubbles') or 0)} stop={bool(data.get('stop'))}"
    )


def _strip_agent_baseline(text: str, baseline: str) -> str:
    """Remove a resposta anterior do agente quando a nova bolha do usuário não apareceu."""
    text = (text or "").strip()
    baseline = (baseline or "").strip()
    if not baseline:
        return text
    if text == baseline:
        return ""
    if text.startswith(baseline):
        return text[len(baseline):].lstrip("\r\n ")
    return text


class MockClient:
    mode = "mock"
    _PNG_1X1 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )

    def __init__(self) -> None:
        self.last_result: dict[str, Any] | None = None

    def complete(
        self, account: dict[str, Any], prompt: str,
        thread_url: str | None = None, references: list[Any] | None = None,
        emulation: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        base_text = f"[mock:{account.get('label')}] Recebi: {prompt[:400]}"
        if references:
            base_text += f" ({len(references)} referência(s))"
        if emulation:
            from tooling import mock_emulated_reply

            text = mock_emulated_reply(
                emulation, prompt, account.get("label") or "mock",
                default_text=base_text,
            )
        else:
            text = base_text
        if not thread_url:
            digest = hashlib.sha256((prompt or "mock").encode("utf-8")).hexdigest()[:12]
            thread_url = f"https://muse.ai/mock/thread/{digest}"
        result = {
            "text": text,
            "model": "muse-spark",
            "usage": {
                "prompt_tokens": max(1, len(prompt.split())),
                "completion_tokens": max(1, len(text.split())),
                "total_tokens": max(2, len(prompt.split()) + len(text.split())),
            },
            "cookies": {},
            "cookies_exp": {},
            "thread_url": thread_url,
            "title": "mock",
        }
        self.last_result = result
        return result

    def stream(
        self, account: dict[str, Any], prompt: str,
        thread_url: str | None = None, references: list[Any] | None = None,
        emulation: dict[str, Any] | None = None,
        **kwargs: Any,
    ):
        result = self.complete(
            account, prompt, thread_url=thread_url, references=references,
            emulation=emulation,
        )
        yield result["text"]

    def generate(
        self, account: dict[str, Any], prompt: str, expect: str = "image",
        references: list[Any] | None = None, timeout: float = 240,
        on_stage=None, **kwargs: Any,
    ) -> dict[str, Any]:
        import base64
        import uuid as _uuid

        for stage in ("abrindo o muse.ai", "enviando prompt",
                      "aguardando vídeo" if expect == "video" else "aguardando imagem",
                      "arquivo baixado"):
            if on_stage:
                try:
                    on_stage(stage)
                except Exception:  # noqa: BLE001
                    pass
        expect = "video" if str(expect).lower() == "video" else "image"
        if expect == "video":
            data = (
                b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
                b"\x00\x00\x00\x08free"
            )
            ext, mime, w, h = ".mp4", "video/mp4", 1280, 720
        else:
            data = base64.b64decode(self._PNG_1X1)
            ext, mime, w, h = ".png", "image/png", 1, 1
        name = _uuid.uuid4().hex + ext
        path = MEDIA_DIR / name
        path.write_bytes(data)
        return {
            "path": str(path), "filename": name, "size": len(data),
            "mime": mime, "kind": expect, "w": w, "h": h,
            "attachment": "mock", "cookies": {}, "cookies_exp": {},
        }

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
  const txtOf = (b) => (b.innerText || '').trim();
  const agents = all.filter((b) => /hatch-agent-bubble-bg/.test(b.className || ''));
  const nonEmpty = agents.filter((b) => txtOf(b).length > 0);
  let lastUser = -1;
  all.forEach((b, i) => {
    if (/chat-user-bubble/.test(b.className || '')) lastUser = i;
  });
  const after = all.slice(lastUser + 1)
    .filter((b) => /hatch-agent-bubble-bg/.test(b.className || ''));
  const afterNonEmpty = after.filter((b) => txtOf(b).length > 0);
  const stop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
    || document.querySelector('button[aria-label*="Stop" i]')
    || document.querySelector('button[aria-label*="停止"]')
    || document.querySelector('button[aria-label*="Parar" i]')
    || document.querySelector('button[aria-label*="Interromper" i]'));
  const users = all.filter((b) => /chat-user-bubble/.test(b.className || '')).length;
  const lastUserBubble = all.filter((b) => /chat-user-bubble/.test(b.className || '')).pop();
  const taVisivel = (e) => e.getClientRects().length > 0
    && getComputedStyle(e).visibility !== 'hidden';
  const tas = [...document.querySelectorAll('textarea')];
  const ta = tas.find(taVisivel) || tas[0] || null;
  const composer = ta ? (ta.value || '') : '';
  return JSON.stringify({
    composer_found: !!ta,
    composer_empty: !composer.trim(),
    composer_len: composer.length,
    bubbles: all.length,
    agents: agents.length,
    cnt: nonEmpty.length,
    txt: nonEmpty.length ? txtOf(nonEmpty[nonEmpty.length - 1]) : '',
    after_cnt: afterNonEmpty.length,
    after_txt: afterNonEmpty.map(txtOf).filter(Boolean).join('\n'),
    stop,
    users,
    last_user_txt: lastUserBubble ? txtOf(lastUserBubble) : '',
  });
}"""

_SCROLL_BOTTOM_JS = r"""() => {
  const els = [...document.querySelectorAll('*')].filter((e) => {
    const s = getComputedStyle(e);
    return (s.overflowY === 'auto' || s.overflowY === 'scroll')
      && e.scrollHeight > e.clientHeight + 100;
  });
  els.sort((a, b) => b.scrollHeight - a.scrollHeight);
  if (els[0]) els[0].scrollTop = els[0].scrollHeight;
  const s = document.scrollingElement || document.body;
  if (s) s.scrollTop = s.scrollHeight;
  return els.length;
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
  const label = /^(?:send(?:\s+message)?|enviar(?:\s+mensagem)?|发送(?:消息)?|發送(?:訊息)?|傳送(?:訊息)?|送出)$/i;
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
      if (b.disabled || b.matches(':disabled') || b.getAttribute('aria-disabled') === 'true'
        || b.closest('[inert]')) {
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
                 thread_url: str | None = None,
                 references: list[Any] | None = None,
                 emulation: dict[str, Any] | None = None) -> dict[str, Any]:
        # emulation só é usada pelo MockClient; o prompt já leva as instruções.
        _ = emulation
        sealed = self._sealed_for(account)
        return self._worker.submit(
            self._complete_sync, account, sealed, prompt, thread_url, references,
            timeout=420,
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
                body = (page.evaluate("document.body ? document.body.innerText.slice(0,1600) : ''") or "").lower()
            except Exception:  # noqa: BLE001
                pass
            url = (page.url or "").lower()
            self._close_ctx(aid)
            if ("/login" in url or "/signup" in url or "/auth" in url
                    or any(x in body for x in ("log in", "sign in", "create an account",
                                               "登录", "entrar", "fazer login"))):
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

    def _send(self, page, prompt: str, base_users: int = 0,
              base: dict[str, Any] | None = None) -> str:
        """Envia o prompt e devolve a evidência que confirmou o envio."""
        if base is None:
            base = self._poll(page)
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
        # Confirma que a mensagem saiu (ver send_evidence). A checagem é feita
        # duas vezes: uma bolha otimista pode desaparecer logo depois.
        data: dict[str, Any] = {}
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(0.25)
            try:
                data = self._poll(page)
                if send_evidence(prompt, data, base, base_users):
                    time.sleep(0.5)
                    again = self._poll(page)
                    how = send_evidence(prompt, again, base, base_users)
                    if how:
                        return how
                    data = again
            except Exception:  # noqa: BLE001
                pass
        raise RuntimeError(
            "o muse.ai não aceitou a mensagem (envio não confirmado)"
            f" [{send_diag(data, base)}]"
        )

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
        thread_url: str | None = None, references: list[Any] | None = None,
    ) -> dict[str, Any]:
        return self._stream_sync(
            account, sealed, prompt, lambda _delta: None, thread_url, references,
        )

    def stream(self, account: dict[str, Any], prompt: str,
               thread_url: str | None = None,
               references: list[Any] | None = None,
               emulation: dict[str, Any] | None = None):
        """Generator que devolve deltas reais conforme o muse.ai escreve."""
        _ = emulation
        sealed = self._sealed_for(account)
        q: queue.Queue = queue.Queue()
        box = self._worker.start_job(
            self._stream_sync, account, sealed, prompt, q.put, thread_url, references,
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
        references: list[Any] | None = None,
    ) -> dict[str, Any]:
        upload_files: list[Path] = []
        try:
            page = self._ensure_page(account, sealed, thread_url=thread_url)
            self._reset_for_chat(page, keep_thread=True)
            if not self._wait_idle(page, timeout=30):
                raise RuntimeError("thread ainda está gerando; tente de novo em instantes")
            if references:
                upload_files, _ = self._attach_refs(page, references)
            else:
                self._clear_attachments(page)
            base = self._poll(page)
            base_users = int(base.get("users") or 0)

            how = self._send(page, prompt, base_users, base)

            deadline = time.time() + 300
            sent_at = time.time()
            last_text = ""
            stable_since = None
            base_after = (base.get("after_txt") or "").strip()
            # Quando o envio foi confirmado só pela atividade do agente, a nova
            # bolha do usuário ainda pode não ter aparecido no DOM.
            got_user = how in ("literal", "normalizado", "estrutural-usuario")
            agent_ok = how == "estrutural-agente"
            while time.time() < deadline:
                time.sleep(0.12)
                data = self._poll(page)
                if int(data.get("users") or 0) > base_users:
                    got_user = True
                text = (data.get("after_txt") or "").strip()
                if not got_user and agent_ok:
                    text = _strip_agent_baseline(text, base_after)
                if got_user or (agent_ok and text):
                    if text:
                        if text != last_text:
                            delta = text[len(last_text):] if text.startswith(last_text) else text
                            if delta:
                                emit(delta)
                            last_text = text
                            stable_since = time.time()
                        elif stable_since is not None:
                            idle = time.time() - stable_since
                            # Stop visível = ainda gerando (pode estar pesquisando/multi-etapa).
                            if not data.get("stop") and idle > 2.0:
                                break
                            if data.get("stop") and idle > 90.0:
                                break
                            if idle > 120.0:
                                break
                if not last_text and time.time() - sent_at > 14.0:
                    try:
                        tail = page.evaluate(
                            "() => (document.body ? document.body.innerText : '').slice(-800)"
                        ) or ""
                    except Exception:  # noqa: BLE001
                        tail = ""
                    if "Still sending" in tail or "Delivery not confirmed" in tail:
                        raise RuntimeError("muse.ai não confirmou a entrega (Still sending)")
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
            for path in upload_files:
                try:
                    path.unlink()
                except OSError:
                    pass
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

    def _composer_alert(self, page) -> str:
        try:
            value = page.evaluate(_COMPOSER_ALERT_JS)
            return value.strip() if isinstance(value, str) else ""
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _allocate_inline_budgets(sizes: list[int], total_budget: int) -> list[int]:
        budgets = [0] * len(sizes)
        ordered = sorted(
            ((idx, max(0, int(sz))) for idx, sz in enumerate(sizes)),
            key=lambda item: item[1],
        )
        remaining = max(0, int(total_budget))
        count = len(ordered)
        for pos, (idx, sz) in enumerate(ordered):
            share = remaining // max(1, count - pos)
            if sz <= share:
                budgets[idx] = sz
                remaining -= sz
            else:
                for tail_idx, _ in ordered[pos:]:
                    budgets[tail_idx] = share
                break
        return budgets

    @staticmethod
    def _compress_image_to_budget(data: bytes, mime: str, max_bytes: int) -> tuple[bytes, str] | None:
        """Reduz uma imagem para caber no orçamento inline do composer (JPEG via Pillow)."""
        try:
            from io import BytesIO
            from PIL import Image
        except Exception:  # noqa: BLE001
            return None
        if max_bytes <= 0 or not (mime or "").startswith("image/"):
            return None
        best: bytes | None = None
        try:
            image = Image.open(BytesIO(data))
            image.load()
            if image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info
            ):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                image = background
            elif image.mode != "RGB":
                image = image.convert("RGB")
            steps = (
                (4096, 92), (3072, 90), (2560, 88), (2048, 86),
                (1600, 84), (1280, 82), (1024, 80), (960, 78),
                (720, 75), (640, 72), (480, 70), (320, 65),
            )
            for max_side, quality in steps:
                copy = image.copy()
                copy.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                buf = BytesIO()
                copy.save(buf, format="JPEG", quality=quality, optimize=True)
                candidate = buf.getvalue()
                if best is None or len(candidate) < len(best):
                    best = candidate
                if len(candidate) <= max_bytes:
                    return candidate, "image/jpeg"
            if best is not None and len(best) < len(data):
                return best, "image/jpeg"
        except Exception:  # noqa: BLE001
            return None
        return None

    def _fit_images_to_inline_budget(
        self, files: list[tuple[int, bytes, str]],
    ) -> tuple[list[tuple[int, bytes, str]], set[str]]:
        img_positions = [
            i for i, (_, _, mime) in enumerate(files) if mime.startswith("image/")
        ]
        extra_hashes: set[str] = set()
        if not img_positions:
            return files, extra_hashes
        non_img_inline = sum(
            len(data) for _, data, mime in files
            if not mime.startswith("image/") and len(data) < 4 * 1024 * 1024
        )
        total_budget = max(
            4 * 1024 * 1024,
            MUSE_IMAGE_INLINE_BUDGET_BYTES - min(2 * 1024 * 1024, non_img_inline),
        )
        budgets = self._allocate_inline_budgets(
            [len(files[i][1]) for i in img_positions], total_budget,
        )
        out = list(files)
        for img_idx, file_pos in enumerate(img_positions):
            index, data, mime = out[file_pos]
            limit = budgets[img_idx]
            if len(data) <= limit:
                continue
            compressed = self._compress_image_to_budget(data, mime, limit)
            if compressed is not None:
                new_data, new_mime = compressed
                extra_hashes.add(hashlib.sha256(new_data).hexdigest())
                print(
                    f"[muse-ref] imagem {index} acima do orçamento inline "
                    f"({len(data)/1048576:.2f} MiB > {limit/1048576:.2f} MiB); "
                    f"comprimida para JPEG {len(new_data)/1048576:.2f} MiB",
                    flush=True,
                )
                out[file_pos] = (index, new_data, new_mime)
        return out, extra_hashes

    def _attach_refs(self, page, references: list[Any]) -> tuple[list[Path], set[str]]:
        import hashlib
        import uuid as _uuid

        if len(references) > MAX_REFERENCE_IMAGES:
            raise ValueError(f"no máximo {MAX_REFERENCE_IMAGES} referências")
        raw_files: list[tuple[int, bytes, str]] = []
        hashes: set[str] = set()
        total = 0
        for index, ref in enumerate(references, 1):
            data, mime = normalize_reference(ref)
            mime = (mime or "").lower()
            total += len(data)
            if len(data) > MAX_REFERENCE_IMAGE_BYTES:
                raise ValueError(f"referência {index} maior que 40 MiB")
            if total > MAX_REFERENCE_TOTAL_BYTES:
                raise ValueError("referências somam mais de 100 MiB")
            raw_files.append((index, data, mime))
            hashes.add(hashlib.sha256(data).hexdigest())

        files: list[Path] = []
        try:
            fitted, extra_hashes = self._fit_images_to_inline_budget(raw_files)
            hashes.update(extra_hashes)
            for index, data, mime in fitted:
                ext = MIME_EXT.get(mime) or ".bin"
                path = UPLOAD_DIR / f"ref_{_uuid.uuid4().hex}{ext}"
                path.write_bytes(data)
                files.append(path)

            self._clear_attachments(page)
            deadline = time.time() + max(30.0, 15.0 * len(files))
            file_input = page.locator("input[type=file]").last
            for expected, path in enumerate(files, 1):
                file_input.set_input_files(str(path))
                retried = False
                retry_at = time.time() + 8.0
                while time.time() < deadline:
                    if self._attached_count(page) >= expected:
                        break
                    alert = self._composer_alert(page)
                    if alert:
                        time.sleep(0.5)
                        if self._attached_count(page) >= expected:
                            break
                        raise RuntimeError(
                            f"o composer do muse.ai recusou o anexo ({alert})"
                        )
                    if not retried and time.time() >= retry_at:
                        retried = True
                        file_input.set_input_files(str(path))
                    time.sleep(0.3)
                else:
                    raise RuntimeError(
                        f"anexo {expected}/{len(files)} não confirmado no composer"
                    )
                if expected < len(files):
                    time.sleep(0.25)
            time.sleep(0.5)
            return files, hashes
        except Exception:
            for path in files:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise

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
            raw_stale = page.evaluate(_PRE_VIEWER_IMGS_JS)
            stale = json.loads(raw_stale) if raw_stale else []
        except Exception:  # noqa: BLE001
            stale = []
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
                raw = page.evaluate(_VIEWER_IMG_JS, {
                    "src": src, "minW": w, "stale": stale,
                })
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
            if page.evaluate(_CLOSE_VIEWER_BTN_JS) == "clicked":
                time.sleep(0.2)
        except Exception:  # noqa: BLE001
            pass
        try:
            page.evaluate(_CLOSE_VIEWER_JS)
        except Exception:  # noqa: BLE001
            pass

    def _open_video_viewer(self, page, poster_src: str, timeout: float = 25.0) -> dict[str, Any] | None:
        """Clica na capa e lê o <video> real dentro do viewer (role=dialog)."""
        try:
            raw_stale = page.evaluate(_DIALOG_VIDEO_SRCS_JS)
            stale = json.loads(raw_stale) if raw_stale else []
        except Exception:  # noqa: BLE001
            stale = []
        try:
            opened = page.evaluate(_OPEN_VIEWER_JS, poster_src)
        except Exception:  # noqa: BLE001
            opened = "error"
        if opened != "clicked":
            print(f"[muse-video] viewer: não abriu ({opened})", flush=True)
            return None
        best, stable = None, 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                raw = page.evaluate(_VIEWER_VIDEO_JS, {"stale": stale})
                cur = json.loads(raw) if raw else None
            except Exception:  # noqa: BLE001
                cur = None
            if not cur:
                continue
            if best and cur["src"] == best["src"]:
                stable += 1
            else:
                best, stable = cur, 0
            if stable >= 2:
                return best
        if not best:
            try:
                raw = page.evaluate(_VIEWER_VIDEO_FALLBACK_JS, {
                    "stale": stale, "poster": poster_src,
                })
                fallback = json.loads(raw) if raw else None
            except Exception:  # noqa: BLE001
                fallback = None
            if fallback and fallback.get("src"):
                return {
                    "src": fallback["src"],
                    "w": int(fallback.get("w") or 0),
                    "h": int(fallback.get("h") or 0),
                }
            self._close_viewer(page)
            return None
        return best

    def _click_builtin_option(self, page) -> str:
        """Clica em opção de usar o canal interno quando o agente só pergunta."""
        try:
            before = page.evaluate(_ACTIVITY_JS) or ""
            raw = page.evaluate(_BUILTIN_OPTION_JS) or ""
        except Exception:  # noqa: BLE001
            return ""
        if not raw or raw == "disabled":
            return ""
        try:
            info = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:  # noqa: BLE001
            return ""
        label = (info.get("t") or "").strip()
        time.sleep(1.5)
        try:
            after = page.evaluate(_ACTIVITY_JS) or ""
        except Exception:  # noqa: BLE001
            after = before
        if after == before and info.get("x") is not None:
            try:
                page.mouse.click(float(info["x"]), float(info["y"]))
                time.sleep(1.0)
            except Exception:  # noqa: BLE001
                pass
        return label or "canal interno"

    def _debug_dump(self, page, expect: str, prompt: str,
                    extra: dict[str, Any]) -> Path | None:
        """Salva o estado da página quando a mídia não é encontrada.

        Fica em data/debug/ (fora do Git). O HTML pode conter o texto da conversa.
        """
        from datetime import datetime

        pasta = DATA / "debug" / (
            f"{expect}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        )
        try:
            pasta.mkdir(parents=True, exist_ok=True)
            diag: dict[str, Any] = {
                "quando": datetime.now().isoformat(timespec="seconds"),
                "expect": expect,
                "prompt": prompt[:1000],
                **extra,
            }
            try:
                diag["attachments"] = self._attachments(page)
            except Exception:  # noqa: BLE001
                pass
            try:
                diag["poll"] = self._poll(page)
            except Exception:  # noqa: BLE001
                pass
            try:
                raw = page.evaluate(_DIAG_JS)
                diag["dom"] = json.loads(raw) if raw else {}
            except Exception:  # noqa: BLE001
                pass
            (pasta / "diagnostico.json").write_text(
                json.dumps(diag, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            try:
                html = page.content()
                (pasta / "pagina.html").write_text(html[:5_000_000], encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
            try:
                page.screenshot(path=str(pasta / "tela.png"), full_page=False)
            except Exception:  # noqa: BLE001
                pass
            print(f"[muse-{expect}] diagnóstico salvo em {pasta}", flush=True)
            # Mantém só os 20 diagnósticos mais recentes.
            try:
                import shutil
                pastas = sorted(p for p in (DATA / "debug").iterdir() if p.is_dir())
                for antiga in pastas[:-20]:
                    shutil.rmtree(antiga, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass
            return pasta
        except Exception as exc:  # noqa: BLE001
            print(f"[muse-{expect}] falha ao salvar diagnóstico: {exc}", flush=True)
            return None

    def _extract_http(self, src: str) -> tuple[bytes, str]:
        """Baixa direto pelo servidor, sem CORS, usando os cookies da conta."""
        import requests
        from urllib.parse import urlparse

        # Nunca manda os cookies do muse.ai para um host arbitrário.
        host = (urlparse(src).hostname or "").lower()
        cookies = self._read_cookies()[0] if (
            host == "muse.ai" or host.endswith(".muse.ai")
        ) else {}
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/124.0 Safari/537.36",
            "Referer": "https://muse.ai/",
        }
        with requests.get(src, headers=headers, cookies=cookies,
                          stream=True, timeout=90) as resp:
            if resp.status_code not in (200, 206):
                raise RuntimeError(f"HTTP {resp.status_code}")
            tipo = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            partes: list[bytes] = []
            total = 0
            for parte in resp.iter_content(1 << 20):
                total += len(parte)
                if total > 500 * 1024 * 1024:
                    raise RuntimeError("vídeo maior que 500 MiB")
                partes.append(parte)
        return b"".join(partes), tipo

    def _extract_video(self, page, fontes: list[str]) -> tuple[bytes, str, str]:
        """Tenta cada URL de vídeo e devolve o primeiro arquivo de vídeo válido."""
        erros: list[str] = []
        vistos: set[str] = set()
        for src in fontes:
            if not src or src in vistos:
                continue
            vistos.add(src)
            data, mime = b"", ""
            try:
                data, mime = self._extract(page, src)
            except Exception as exc:  # noqa: BLE001
                erro_pagina = str(exc)[:120]
            else:
                erro_pagina = ""
            sniff = _sniff_mime(data)
            tipo = (mime or "").lower()
            if tipo.startswith("video/") or sniff.startswith("video/"):
                return data, mime or sniff, src
            # fetch na página pode falhar por CORS ou voltar HTML de erro.
            try:
                data, mime = self._extract_http(src)
            except Exception as exc:  # noqa: BLE001
                erros.append(
                    f"{src[:80]}: {erro_pagina or str(exc)[:120]}"
                )
                continue
            sniff = _sniff_mime(data)
            tipo = (mime or "").lower()
            if tipo.startswith("video/") or sniff.startswith("video/"):
                return data, mime or sniff, src
            erros.append(f"{src[:80]}: veio {mime or sniff or 'tipo desconhecido'}")
        raise RuntimeError("não consegui baixar o vídeo: " + " | ".join(erros[:4]))

    def generate(
        self,
        account: dict[str, Any],
        prompt: str,
        expect: str = "image",
        references: list[Any] | None = None,
        timeout: float = 240,
        on_stage=None,
    ) -> dict[str, Any]:
        sealed = self._sealed_for(account)
        return self._worker.submit(
            self._generate_sync, account, sealed, prompt, expect,
            list(references or []), float(timeout), on_stage, timeout=timeout + 120,
        )

    def _generate_sync(
        self,
        account: dict[str, Any],
        sealed: dict[str, Any],
        prompt: str,
        expect: str,
        references: list[Any],
        timeout: float,
        on_stage=None,
    ) -> dict[str, Any]:
        import hashlib
        import uuid as _uuid

        def etapa(mensagem: str) -> None:
            if on_stage:
                try:
                    on_stage(mensagem)
                except Exception:  # noqa: BLE001
                    pass

        def video_ext(url: str) -> bool:
            return bool(re.search(r"\.(mp4|webm|mov)(\?|$)", url or "", re.I))

        etapa("abrindo o muse.ai")
        page = self._ensure_page(account, sealed)
        midias_rede: list[dict[str, Any]] = []

        def ao_responder(resp) -> None:
            try:
                url = resp.url
                tipo = (resp.headers.get("content-type") or "").lower()
                if resp.status not in (200, 206):
                    return
                if url.startswith("blob:"):
                    return
                if re.search(r"avatar|charm|mascot|/videos/avatars/|hatch\.mp4|"
                             r"status-panel|poster", url, re.I):
                    return
                if "video/" not in tipo and not re.search(
                        r"\.(mp4|webm|mov)(\?|$)", url, re.I):
                    return
                if any(item["url"] == url for item in midias_rede):
                    return
                midias_rede.append({
                    "url": url, "tipo": tipo, "status": resp.status,
                    "tamanho": resp.headers.get("content-length"),
                    "at": time.time(),
                })
            except Exception:  # noqa: BLE001
                pass

        page.goto(THREAD_URL, wait_until="domcontentloaded", timeout=60000)
        if not self._wait_ready(page, timeout=45):
            raise RuntimeError("muse.ai não carregou o composer para geração")

        files: list[Path] = []
        upload_hashes: set[str] = set()
        ouvinte = False
        try:
            if references:
                files, upload_hashes = self._attach_refs(page, references)
            else:
                self._clear_attachments(page)

            try:
                page.wait_for_timeout(1500)
            except Exception:  # noqa: BLE001
                time.sleep(1.5)
            before = self._attachments(page)
            baseline: set[str] = set()
            for a in before:
                for key in ("src", "vSrc", "iSrc", "poster"):
                    if a.get(key):
                        baseline.add(a[key])
                for link in a.get("links") or []:
                    if link.get("href"):
                        baseline.add(link["href"])
            base_media_att_cnt = 0
            for a in before:
                tid = (a.get("tid") or "").lower()
                has_video = bool(a.get("hasVideo"))
                src = a.get("src") or ""
                is_doc = ("presentation-file" in tid) or tid.endswith("-file")
                if expect == "video":
                    is_card = ("video" in tid or bool(a.get("videoWrapper")) or has_video
                               or bool(a.get("vSrc")) or video_ext(src))
                else:
                    is_card = (not is_doc) and (
                        "image" in tid or (not has_video and not video_ext(src)))
                if is_card:
                    base_media_att_cnt += 1
            base_agent = int(self._poll(page).get("cnt") or 0)
            etapa("enviando prompt")
            self._send(page, prompt)
            momento_envio = time.time()
            try:
                page.on("response", ao_responder)
                ouvinte = True
            except Exception:  # noqa: BLE001
                pass
            etapa("aguardando vídeo" if expect == "video" else "aguardando imagem")

            deadline = time.time() + timeout
            inicio = time.time()
            last_log = 0.0
            stable_src, stable_n = "", 0
            viewer_fail_src, viewer_fails = "", 0
            viewer_retry_at = 0.0
            option_clicks = 0
            option_txt, option_stable, option_retry_at = "", 0, 0.0
            claim_txt, claim_since = "", 0.0
            refusal_last, refusal_stable = "", 0
            quota_last, quota_stable = "", 0
            last_txt, txt_stable = "", 0
            seen_stop = False
            sent_retry_at = 25.0
            resent = False
            motivo = ""
            atts: list[dict[str, Any]] = []
            previews_vistos: dict[str, dict[str, Any]] = {}

            def key_of(a: dict[str, Any]) -> str:
                if expect == "video":
                    return a.get("vSrc") or (a.get("src") if video_ext(a.get("src") or "") else "")
                return a.get("src") or ""

            while time.time() < deadline:
                time.sleep(0.7)
                try:
                    page.evaluate(_SCROLL_BOTTOM_JS)
                except Exception:  # noqa: BLE001
                    pass
                atts = self._attachments(page)
                matching: list[dict[str, Any]] = []
                previews: list[dict[str, Any]] = []
                pending_card = False
                media_att_cnt = 0
                for a in atts:
                    tid = (a.get("tid") or "").lower()
                    if "presentation-file" in tid or tid.endswith("-file"):
                        continue
                    src = a.get("src") or ""
                    v_src = a.get("vSrc") or ""
                    has_video = bool(a.get("hasVideo"))
                    if expect == "video":
                        is_match = (has_video or bool(v_src) or video_ext(src)
                                    or bool(a.get("videoWrapper")))
                        if ("video" in tid or a.get("videoWrapper")) and (
                            (src and src not in baseline)
                            or (not src and len(atts) > base_media_att_cnt)
                        ):
                            pending_card = True
                        is_media_card = is_match or ("video" in tid) or bool(a.get("videoWrapper"))
                    else:
                        is_match = (bool(src) and "video" not in tid
                                    and not a.get("videoWrapper")
                                    and ("image" in tid or (not has_video and not video_ext(src))))
                        is_media_card = is_match or ("image" in tid)
                    if is_match:
                        matching.append(a)
                    if is_media_card:
                        media_att_cnt += 1
                    if expect == "video" and not is_match and (
                            has_video or a.get("poster") or "video" in tid
                            or a.get("videoWrapper")):
                        previews.append(a)
                        if src:
                            previews_vistos[src] = a
                unseen = [a for a in matching if key_of(a) and key_of(a) not in baseline]
                att = (unseen[-1] if unseen else (matching[-1] if matching else None))
                if att:
                    src = att.get("src") or ""
                    v_src = att.get("vSrc") or ""
                    w = int(att.get("w") or 0)
                    h = int(att.get("h") or 0)
                    if expect == "video":
                        check_src = v_src or (src if video_ext(src) else "")
                    else:
                        check_src = src
                    if check_src and check_src not in baseline:
                        if (w > 0 and h > 0) or (check_src == stable_src and stable_n >= 1):
                            candidate = dict(att)
                            etapa("vídeo detectado" if expect == "video" else "imagem detectada")
                            try:
                                selected = check_src
                                out_w, out_h = w, h
                                if expect == "image":
                                    full = self._full_image_src(page, candidate)
                                    data, mime = b"", ""
                                    try:
                                        if full:
                                            try:
                                                data, mime = self._extract(page, full["src"])
                                                selected = full["src"]
                                                out_w, out_h = full["w"], full["h"]
                                                if hashlib.sha256(data).hexdigest() in upload_hashes:
                                                    data = b""
                                            except Exception:  # noqa: BLE001
                                                data = b""
                                        if not data:
                                            data, mime = self._extract(page, candidate.get("src") or "")
                                            selected = candidate.get("src") or ""
                                            out_w, out_h = candidate.get("w"), candidate.get("h")
                                    finally:
                                        self._close_viewer(page)
                                else:
                                    fontes = [candidate.get("vSrc") or "",
                                              candidate.get("src") if video_ext(candidate.get("src") or "") else ""]
                                    corte = momento_envio
                                    fontes.extend(
                                        m["url"] for m in reversed(midias_rede)
                                        if m.get("at", 0) >= corte
                                        and not re.search(r"\.m3u8(\?|$)", m["url"], re.I)
                                    )
                                    data, mime, selected = self._extract_video(page, fontes[:6])
                                    out_w, out_h = candidate.get("w"), candidate.get("h")
                                    if candidate.get("viewer"):
                                        self._close_viewer(page)
                                digest = hashlib.sha256(data).hexdigest()
                                if digest in upload_hashes:
                                    for k in ("src", "vSrc", "iSrc", "poster"):
                                        if candidate.get(k):
                                            baseline.add(candidate[k])
                                    stable_src, stable_n = "", 0
                                    print("[muse-media] anexo devolvido é a própria referência; aguardando resultado", flush=True)
                                    continue
                                etapa("baixando arquivo")
                                ext = (
                                    MIME_EXT.get((mime or "").lower())
                                    or MIME_EXT.get(_sniff_mime(data))
                                    or Path(selected.split("?")[0]).suffix
                                    or ".bin"
                                )
                                kind = "video" if ext in (".mp4", ".webm", ".mov", ".3gp") else "image"
                                if expect == "video" and kind != "video":
                                    raise RuntimeError(f"esperava vídeo, recebi {kind} ({ext})")
                                name = _uuid.uuid4().hex + ext
                                path = MEDIA_DIR / name
                                path.write_bytes(data)
                                etapa("arquivo baixado")
                                cookies, expires = self._read_cookies()
                                return {
                                    "path": str(path),
                                    "filename": name,
                                    "size": len(data),
                                    "mime": mime,
                                    "kind": kind,
                                    "w": out_w,
                                    "h": out_h,
                                    "attachment": candidate.get("tid") or "",
                                    "cookies": cookies,
                                    "cookies_exp": expires,
                                }
                            except Exception as exc:  # noqa: BLE001
                                motivo = str(exc)
                                if candidate.get("viewer"):
                                    self._close_viewer(page)
                                if expect == "video":
                                    pasta = self._debug_dump(page, expect, prompt, {
                                        "fase": "erro ao baixar",
                                        "src_escolhido": str(candidate.get("vSrc") or candidate.get("src"))[:300],
                                        "midias_rede": midias_rede,
                                        "erro": motivo[:500],
                                    })
                                    raise RuntimeError(
                                        f"erro ao baixar o vídeo: {exc}"
                                        + (f" | diagnóstico: {pasta}" if pasta else "")
                                    ) from exc
                                raise
                        if check_src == stable_src:
                            stable_n += 1
                        else:
                            stable_src, stable_n = check_src, 0
                    elif (expect == "video" and not check_src
                          and (att.get("videoWrapper") or att.get("poster")
                               or "video" in (att.get("tid") or "").lower())
                          and src and src not in baseline
                          and time.time() >= viewer_retry_at):
                        viewer_retry_at = time.time() + 20.0
                        etapa("abrindo o player do vídeo")
                        resolved = self._open_video_viewer(page, src)
                        if resolved and resolved.get("src") and resolved["src"] not in baseline:
                            candidate = dict(att)
                            candidate.update({
                                "vSrc": resolved["src"],
                                "w": int(resolved.get("w") or 0),
                                "h": int(resolved.get("h") or 0),
                                "viewer": True,
                            })
                            etapa("vídeo detectado")
                            try:
                                fontes = [candidate["vSrc"]] + [
                                    m["url"] for m in reversed(midias_rede)
                                    if m.get("at", 0) >= momento_envio
                                ]
                                data, mime, selected = self._extract_video(page, fontes[:6])
                                out_w, out_h = candidate.get("w"), candidate.get("h")
                            finally:
                                self._close_viewer(page)
                            digest = hashlib.sha256(data).hexdigest()
                            if digest in upload_hashes:
                                baseline |= {src, candidate["vSrc"]}
                                viewer_fail_src, viewer_fails = "", 0
                                print("[muse-video] vídeo devolvido é a referência; aguardando resultado", flush=True)
                                continue
                            etapa("baixando arquivo")
                            ext = (
                                MIME_EXT.get((mime or "").lower())
                                or MIME_EXT.get(_sniff_mime(data))
                                or Path(selected.split("?")[0]).suffix
                                or ".mp4"
                            )
                            kind = "video" if ext in (".mp4", ".webm", ".mov", ".3gp") else "image"
                            if kind != "video":
                                raise RuntimeError(f"esperava vídeo, recebi {kind} ({ext})")
                            name = _uuid.uuid4().hex + ext
                            path = MEDIA_DIR / name
                            path.write_bytes(data)
                            etapa("arquivo baixado")
                            cookies, expires = self._read_cookies()
                            return {
                                "path": str(path), "filename": name, "size": len(data),
                                "mime": mime, "kind": kind, "w": out_w, "h": out_h,
                                "attachment": candidate.get("tid") or "viewer",
                                "cookies": cookies, "cookies_exp": expires,
                            }
                        if src == viewer_fail_src:
                            viewer_fails += 1
                        else:
                            viewer_fail_src, viewer_fails = src, 1
                        if viewer_fails >= _MEDIA_VIEWER_MAX_FAILURES:
                            pasta = self._debug_dump(page, expect, prompt, {
                                "fase": "viewer falhou",
                                "viewer_fails": viewer_fails,
                                "src": src[:300],
                            })
                            raise RuntimeError(
                                "vídeo apareceu no chat, mas o player não carregou "
                                f"após {viewer_fails} tentativas"
                                + (f" | diagnóstico: {pasta}" if pasta else "")
                            )

                now = time.time()
                if now - last_log > 15:
                    last_log = now
                    total_videos = sum(1 for a in atts if a.get("vSrc") or a.get("videoWrapper"))
                    print(
                        f"[muse-{expect}] {int(now - inicio)}s "
                        f"anexos={len(atts)} videos={total_videos} "
                        f"previews={len(previews)} urls_video={len(midias_rede)}",
                        flush=True,
                    )

                data = self._poll(page)
                cur_cnt = int(data.get("cnt") or 0)
                cur_txt = (data.get("after_txt") or data.get("txt") or "").strip()
                has_stop = bool(data.get("stop"))
                seen_stop = seen_stop or has_stop
                elapsed = now - inicio

                if elapsed > sent_retry_at and cur_cnt <= base_agent:
                    try:
                        unsent_atts = int(page.evaluate(_ATTACHED_COUNT_JS) or 0)
                        unsent_text = int(page.evaluate(
                            "() => ((document.querySelector('textarea') || {}).value || '').length"
                        ) or 0)
                    except Exception:  # noqa: BLE001
                        unsent_atts, unsent_text = 0, 0
                    if unsent_atts or unsent_text:
                        if not resent:
                            resent = True
                            sent_retry_at = elapsed + 35
                            try:
                                page.evaluate(_CLICK_SEND_JS)
                            except Exception:  # noqa: BLE001
                                pass
                        elif elapsed > 60.0:
                            raise RuntimeError(
                                f"o prompt ficou preso no composer ({unsent_atts} anexo(s), "
                                f"{unsent_text} caractere(s)) e não foi enviado"
                            )

                if elapsed > 30.0 and cur_cnt <= base_agent:
                    try:
                        tail = page.evaluate(
                            "() => (document.body ? document.body.innerText.slice(-1200) : '')"
                        ) or ""
                    except Exception:  # noqa: BLE001
                        tail = ""
                    if re.search(r"Still sending|Delivery not confirmed", tail, re.I):
                        raise RuntimeError("muse.ai não confirmou a entrega da mensagem (Still sending)")

                if (expect == "video" and option_clicks < 3 and cur_cnt > base_agent
                        and cur_txt and not has_stop and not pending_card
                        and media_att_cnt <= base_media_att_cnt
                        and not _media_quota_exhausted(cur_txt)):
                    if cur_txt == option_txt:
                        option_stable += 1
                    else:
                        option_txt, option_stable = cur_txt, 0
                    if option_stable >= 3 and now >= option_retry_at:
                        option_retry_at = now + 3.0
                        clicked = self._click_builtin_option(page)
                        if clicked:
                            option_clicks += 1
                            print(
                                f"[muse-video] opção de canal interno clicada: {clicked}",
                                flush=True,
                            )
                            option_txt, option_stable = "", 0
                            last_txt, txt_stable = "", 0
                            claim_txt, claim_since = "", 0.0
                            refusal_last, refusal_stable = "", 0
                            continue
                else:
                    option_txt, option_stable = "", 0

                refusal_source = cur_txt if cur_cnt > base_agent else ""
                refusal = _media_refusal_text(refusal_source, expect)
                if refusal and not has_stop and (cur_cnt > base_agent or media_att_cnt <= base_media_att_cnt):
                    if refusal == refusal_last:
                        refusal_stable += 1
                    else:
                        refusal_last, refusal_stable = refusal, 0
                    if refusal_stable >= 4 and elapsed > 8.0:
                        if _media_quota_exhausted(refusal_source):
                            raise RuntimeError(f"muse.ai sem cota de mídia: {_clean_model_text(refusal_source)}")
                        raise RuntimeError(f"o muse.ai recusou gerar: {refusal}")
                else:
                    refusal_last, refusal_stable = "", 0

                if cur_cnt > base_agent and cur_txt and not has_stop:
                    if _media_quota_exhausted(cur_txt):
                        if cur_txt == quota_last:
                            quota_stable += 1
                        else:
                            quota_last, quota_stable = cur_txt, 0
                        if quota_stable >= 3 and elapsed > 5.0:
                            raise RuntimeError(
                                f"muse.ai sem cota de mídia: {_clean_model_text(cur_txt)}"
                            )
                    else:
                        quota_last, quota_stable = "", 0

                    if (not pending_card and media_att_cnt <= base_media_att_cnt
                            and _media_completion_claim(cur_txt)):
                        txt_stable = 0
                        if cur_txt == claim_txt:
                            if claim_since and now - claim_since >= 30.0:
                                raise RuntimeError(
                                    "o modelo disse que o resultado ficou pronto, mas "
                                    "nenhum anexo apareceu em 30s: "
                                    + _clean_model_text(cur_txt)
                                )
                        else:
                            claim_txt, claim_since = cur_txt, now
                    else:
                        claim_txt, claim_since = "", 0.0
                        is_media_report = _media_status_pending(cur_txt) or (
                            pending_card and not _media_service_busy(cur_txt)
                            and not re.search(r"falh|erro|não|nao|failed|unable|cannot", cur_txt, re.I)
                        )
                        if not is_media_report:
                            if cur_txt == last_txt:
                                txt_stable += 1
                            else:
                                last_txt, txt_stable = cur_txt, 0
                            if txt_stable >= 12 and elapsed > 8.0:
                                clean = _clean_model_text(cur_txt)
                                if _media_quota_exhausted(cur_txt):
                                    raise RuntimeError(f"muse.ai sem cota de mídia: {clean}")
                                if _media_service_busy(cur_txt):
                                    raise RuntimeError(
                                        f"serviço de mídia do muse.ai indisponível: {clean}"
                                    )
                                if re.search(
                                    r"This message couldn['’]t be displayed|"
                                    r"Message formatting couldn['’]t load|"
                                    r"\bScheduled\s+task\b|"
                                    r"não foi possível exibir|falha ao formatar",
                                    cur_txt, re.I,
                                ):
                                    raise RuntimeError(f"muse.ai retornou erro/bloqueio: {clean}")
                                raise RuntimeError(
                                    f"o modelo não gerou mídia, só texto: {clean}"
                                )
                        else:
                            txt_stable = 0
                else:
                    txt_stable = 0
                    quota_last, quota_stable = "", 0
                    claim_txt, claim_since = "", 0.0

                if (expect == "video" and seen_stop and not has_stop
                        and (page.url or "").rstrip("/").endswith("/thread/new")
                        and cur_cnt <= base_agent and media_att_cnt <= base_media_att_cnt
                        and elapsed >= 180.0):
                    raise RuntimeError("o muse.ai não criou a thread de vídeo (sem resposta)")

            atts_now = atts
            pasta = self._debug_dump(page, expect, prompt, {
                "fase": "tempo esgotado",
                "timeout_s": timeout,
                "motivo_ultima_tentativa": motivo,
                "midias_rede": midias_rede,
                "previews": list(previews_vistos.values())[-5:],
                "anexos": len(atts_now),
            })
            raise RuntimeError(
                "tempo esgotado sem novo resultado de mídia"
                + (f" | diagnóstico: {pasta}" if pasta else "")
            )
        finally:
            if ouvinte:
                try:
                    page.remove_listener("response", ao_responder)
                except Exception:  # noqa: BLE001
                    pass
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
