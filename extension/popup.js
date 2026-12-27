/* SPDX-License-Identifier: AGPL-3.0-or-later */
/* Copyright (C) 2026 Impa365 */
/* Muse Router Connector — importa a sessão do muse.ai para o router. */
const DEFAULT_ROUTER = 'http://127.0.0.1:8787';
const IMPORTANT = ['hatch_sess', 'hatch_gw', 'hatch_vml', 'hatch_native_auth_device', '__Host-hatch_one_tap'];

const $ = (id) => document.getElementById(id);

function setPill(el, kind, text) {
  el.className = 'pill ' + kind;
  el.textContent = text;
}

function mask(value) {
  if (!value) return '';
  if (value.length <= 12) return value.slice(0, 3) + '…';
  return value.slice(0, 6) + '…' + value.slice(-4);
}

function fmtDate(seconds) {
  if (!seconds) return 'sessão';
  try {
    return new Date(seconds * 1000).toLocaleDateString('pt-BR');
  } catch (e) {
    return 'sessão';
  }
}

function normalizeBase(url) {
  return (url || '').trim().replace(/\/+$/, '');
}

async function getSettings() {
  const s = await chrome.storage.local.get({ routerUrl: DEFAULT_ROUTER, routerKey: '' });
  return {
    routerUrl: normalizeBase(s.routerUrl) || DEFAULT_ROUTER,
    routerKey: s.routerKey || ''
  };
}

async function readMuseCookies() {
  // Usa o cookie store da janela atual: extensões "spanning" compartilham o
  // perfil normal com janelas anônimas, então não dá para adivinhar o store.
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const stores = await chrome.cookies.getAllCookieStores();
  const store = tab && stores.find((s) => s.tabIds.includes(tab.id));
  if (!store) {
    throw new Error('Não consegui identificar o cookie store desta janela. Abra o popup na janela logada no muse.ai.');
  }
  const all = await chrome.cookies.getAll({
    url: 'https://muse.ai/api/session',
    storeId: store.id
  });
  const usable = all.filter((c) => c.value && (!c.expirationDate || c.expirationDate * 1000 > Date.now()));
  const byName = new Map();
  for (const c of usable) {
    const prev = byName.get(c.name);
    if (!prev) {
      byName.set(c.name, c);
      continue;
    }
    // Prefer path "/" and the cookie that expires later
    const score = (x) => (x.path === '/' ? 1000000000000 : 0) + (x.expirationDate || 0);
    if (score(c) > score(prev)) byName.set(c.name, c);
  }
  return {
    all: usable,
    primary: IMPORTANT.map((n) => byName.get(n)).filter(Boolean),
    map: byName,
    header: usable.map((c) => `${c.name}=${c.value}`).join('; ')
  };
}

function renderCookies(data) {
  const list = $('cookieList');
  list.innerHTML = '';
  if (!data.primary.length) {
    $('sessionOut').textContent = 'Nenhuma cookie importante encontrada. Faça login no muse.ai e clique em “Ler cookies”.';
    $('sessionOut').className = 'hint err';
    setPill($('sessionStatus'), 'err', 'sem sessão');
    $('connect').disabled = true;
    return;
  }
  const hasSess = !!data.map.get('hatch_sess');
  setPill($('sessionStatus'), hasSess ? 'ok' : 'warn', hasSess ? 'sessão encontrada' : 'sem hatch_sess');
  $('sessionOut').textContent = hasSess
    ? 'Sessão pronta. Confira a validade antes de conectar.'
    : 'Achei cookies, mas falta o hatch_sess. Faça login no muse.ai.';
  $('sessionOut').className = 'hint ' + (hasSess ? 'ok' : 'err');

  for (const c of data.primary) {
    const li = document.createElement('li');
    const left = document.createElement('span');
    left.className = 'name';
    left.textContent = c.name;
    const right = document.createElement('span');
    right.className = 'val';
    right.textContent = mask(c.value) + ' · ' + fmtDate(c.expirationDate);
    li.appendChild(left);
    li.appendChild(right);
    list.appendChild(li);
  }
  $('connect').disabled = !hasSess;
}

async function refreshSession() {
  try {
    const data = await readMuseCookies();
    window.__museCookies = data;
    renderCookies(data);
    return data;
  } catch (e) {
    setPill($('sessionStatus'), 'err', 'erro');
    $('sessionOut').textContent = 'Erro ao ler cookies: ' + (e.message || e);
    $('connect').disabled = true;
    return null;
  }
}

async function testRouter() {
  const { routerUrl, routerKey } = await getSettings();
  const out = $('routerOut');
  out.className = 'hint';
  out.textContent = 'Testando ' + routerUrl + '...';
  try {
    const res = await fetch(routerUrl + '/health', {
      headers: routerKey ? { Authorization: 'Bearer ' + routerKey } : {}
    });
    if (res.ok) {
      setPill($('routerStatus'), 'ok', 'online');
      out.className = 'hint ok';
      out.textContent = 'Router respondeu HTTP ' + res.status + '.';
    } else {
      setPill($('routerStatus'), 'warn', 'HTTP ' + res.status);
      out.className = 'hint err';
      out.textContent = 'Router respondeu HTTP ' + res.status + '.';
    }
  } catch (e) {
    setPill($('routerStatus'), 'err', 'offline');
    out.className = 'hint err';
    out.textContent = 'Não consegui conectar. O router está rodando em ' + routerUrl + '?';
  }
}

async function saveRouter() {
  const url = normalizeBase($('routerUrl').value) || DEFAULT_ROUTER;
  const key = $('routerKey').value.trim();
  await chrome.storage.local.set({ routerUrl: url, routerKey: key });
  $('routerUrl').value = url;
  $('routerOut').className = 'hint ok';
  $('routerOut').textContent = 'Router salvo.';
  await testRouter();
}

async function ensurePermission(routerUrl) {
  let origin;
  try {
    origin = new URL(routerUrl).origin + '/*';
  } catch (e) {
    throw new Error('URL do router inválida.');
  }
  const local = origin.startsWith('http://127.0.0.1/') || origin.startsWith('http://localhost/');
  if (local) return;
  const has = await chrome.permissions.contains({ origins: [origin] });
  if (has) return;
  const granted = await chrome.permissions.request({ origins: [origin] });
  if (!granted) throw new Error('Permissão para acessar ' + origin + ' não foi concedida.');
}

async function connect() {
  const out = $('connectOut');
  const btn = $('connect');
  out.className = 'hint';
  const data = window.__museCookies || (await refreshSession());
  if (!data || !data.map.get('hatch_sess')) {
    out.className = 'hint err';
    out.textContent = 'Sem hatch_sess. Faça login no muse.ai primeiro.';
    return;
  }
  const { routerUrl, routerKey } = await getSettings();
  if (!routerUrl) {
    out.className = 'hint err';
    out.textContent = 'Configure a URL do router.';
    return;
  }
  btn.disabled = true;
  out.textContent = 'Enviando sessão para ' + routerUrl + '...';
  try {
    await ensurePermission(routerUrl);
    const payload = {
      provider: 'muse',
      source: 'muse-router-connector',
      version: chrome.runtime.getManifest().version,
      captured_at: new Date().toISOString(),
      user_agent: navigator.userAgent,
      cookies: data.all.map((c) => ({
        name: c.name,
        value: c.value,
        domain: c.domain,
        path: c.path,
        expirationDate: c.expirationDate || null,
        httpOnly: !!c.httpOnly,
        secure: !!c.secure,
        sameSite: c.sameSite || null
      })),
      cookie_header: data.header
    };
    const res = await fetch(routerUrl + '/connect/muse/cookie', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(routerKey ? { Authorization: 'Bearer ' + routerKey } : {})
      },
      body: JSON.stringify(payload)
    });
    const text = await res.text();
    let body = null;
    try { body = JSON.parse(text); } catch (e) {}
    if (res.ok && body && body.ok) {
      const label = (body.account && (body.account.label || body.account.email)) || 'conta Muse';
      out.className = 'hint ok';
      out.textContent = 'Conectado: ' + label + ' (HTTP ' + res.status + ')';
      setPill($('routerStatus'), 'ok', 'conectado');
    } else {
      out.className = 'hint err';
      out.textContent = 'Router recusou: HTTP ' + res.status + ' · ' + (body && body.error ? body.error : text.slice(0, 300));
    }
  } catch (e) {
    out.className = 'hint err';
    out.textContent = 'Erro: ' + (e.message || e);
  } finally {
    btn.disabled = false;
  }
}

async function init() {
  const { routerUrl, routerKey } = await getSettings();
  $('routerUrl').value = routerUrl;
  $('routerKey').value = routerKey;
  $('ver').textContent = 'v' + chrome.runtime.getManifest().version;

  $('saveRouter').addEventListener('click', saveRouter);
  $('testRouter').addEventListener('click', testRouter);
  $('readCookies').addEventListener('click', refreshSession);
  $('connect').addEventListener('click', connect);
  $('openMuse').addEventListener('click', () => chrome.tabs.create({ url: 'https://muse.ai/' }));

  await refreshSession();
  await testRouter();
}

init();
