/* SPDX-License-Identifier: AGPL-3.0-or-later */
/* Copyright (C) 2026 Impa365 */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const state = {
  status: null,
  view: 'dashboard',
  mediaFilter: 'all',
  apiKey: '',
  proxyAccount: null,
  audit: [],
};

const TITLES = {
  dashboard: ['Visão geral', 'Sua API OpenAI para o muse.ai.'],
  accounts: ['Contas', 'Sessões, quotas e proxies isolados.'],
  tasks: ['Tarefas', 'Imagens e vídeos em andamento e concluídos.'],
  media: ['Mídia', 'Tudo o que já foi gerado.'],
  security: ['Segurança', 'Chaves, senha e auditoria.'],
};

function esc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function bytes(n) {
  if (n == null) return '—';
  if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
  if (n >= 1024) return Math.round(n / 1024) + ' KB';
  return n + ' B';
}

function fmtDate(ts) {
  if (!ts) return '—';
  return new Date(ts * 1000).toLocaleString('pt-BR', {
    day: '2-digit', month: '2-digit', year: 'numeric',
    hour: '2-digit', minute: '2-digit',
  });
}

function rel(ts) {
  if (!ts) return '—';
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (diff < 60) return 'agora';
  if (diff < 3600) return Math.floor(diff / 60) + ' min';
  if (diff < 86400) return Math.floor(diff / 3600) + ' h';
  return Math.floor(diff / 86400) + ' d';
}

let toastTimer = null;
function toast(message, bad = false) {
  const el = $('#toast');
  el.textContent = message;
  el.className = 'toast show' + (bad ? ' bad' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = 'toast'; }, 4200);
}

async function api(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const headers = Object.assign({}, options.headers || {});
  if (method !== 'GET' && method !== 'HEAD') headers['X-Muse-CSRF'] = '1';
  if (options.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, Object.assign({ credentials: 'same-origin' }, options, { headers }));
  const text = await response.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch (e) { /* texto puro */ }
  if (response.status === 401) {
    showLogin();
    throw new Error('Sessão expirada. Entre novamente.');
  }
  if (!response.ok) {
    const detail = body && (body.detail || body.error);
    throw new Error(typeof detail === 'string' ? detail : 'HTTP ' + response.status);
  }
  return body;
}

function showLogin() {
  $('#login').classList.remove('hidden');
  $('#app').classList.add('hidden');
  setTimeout(() => $('#password').focus(), 50);
}

function hideLogin() {
  $('#login').classList.add('hidden');
  $('#app').classList.remove('hidden');
}

async function login(password) {
  const response = await fetch('/admin/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ password }),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail || 'Não consegui entrar.');
}

function setView(view) {
  state.view = view;
  $$('.nav-item').forEach((el) => el.classList.toggle('active', el.dataset.view === view));
  $$('.view').forEach((el) => el.classList.toggle('active', el.id === 'view-' + view));
  const [title, subtitle] = TITLES[view] || TITLES.dashboard;
  $('#pageTitle').textContent = title;
  $('#pageSubtitle').textContent = subtitle;
  if (view === 'security') loadAudit().catch(() => {});
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function statusPill(account) {
  if (account.expired) return '<span class="pill err">expirada</span>';
  if (account.ok === true) return '<span class="pill ok">conectada</span>';
  if (account.ok === false) return '<span class="pill err">erro</span>';
  return '<span class="pill warn">não testada</span>';
}

function quotaBlock(account) {
  const quota = account.quota;
  if (!quota || !quota.found || quota.weekly_used_pct == null) {
    return `<div class="quota-line"><div class="quota-top"><span>Quota semanal</span><span>—</span></div><div class="quota-bar"><span style="width:0%"></span></div></div>`;
  }
  const used = Math.max(0, Math.min(100, Number(quota.weekly_used_pct) || 0));
  const cls = used >= 85 ? 'err' : used >= 60 ? 'warn' : '';
  const reset = quota.weekly_reset ? ` · renova ${esc(quota.weekly_reset)}` : '';
  return `<div class="quota-line">
    <div class="quota-top"><span>Quota semanal${reset}</span><span>${used}%</span></div>
    <div class="quota-bar"><span class="${cls}" style="width:${used}%"></span></div>
  </div>`;
}

function accountCard(account, compact = false) {
  const initial = esc((account.label || 'M').trim().charAt(0).toUpperCase());
  const proxy = account.proxy && account.proxy.server
    ? esc(account.proxy.server + (account.proxy.username ? ' · ' + account.proxy.username : ''))
    : 'direto';
  const actions = compact
    ? `<button class="btn ghost small" data-goto="accounts">Gerenciar</button>`
    : `<button class="btn ghost small" data-act="renew" data-id="${esc(account.id)}">Renovar</button>
       <button class="btn ghost small" data-act="quota" data-id="${esc(account.id)}">Quota</button>
       <button class="btn ghost small" data-act="probe" data-id="${esc(account.id)}">Testar</button>
       <button class="btn ghost small" data-act="proxy" data-id="${esc(account.id)}">Proxy</button>
       <button class="btn ghost small" data-act="toggle" data-id="${esc(account.id)}">${account.enabled ? 'Desativar' : 'Ativar'}</button>
       <button class="btn danger small" data-act="del" data-id="${esc(account.id)}">Excluir</button>`;
  return `<article class="account-card">
    <div class="account-top">
      <div class="avatar">${initial}</div>
      <div class="account-name">
        <strong>${esc(account.label || account.id)}</strong>
        <span>${esc(account.id)}</span>
      </div>
      <div style="margin-left:auto">${statusPill(account)}</div>
    </div>
    ${quotaBlock(account)}
    <div class="account-meta">
      <div><b>${esc(fmtDate(account.expires_at))}</b>validade</div>
      <div><b>${esc(rel(account.last_keepalive_at))}</b>keepalive</div>
      <div><b>${proxy}</b>proxy</div>
      <div><b>${account.enabled ? 'ativa' : 'desativada'}</b>estado</div>
    </div>
    <div class="account-actions">${actions}</div>
  </article>`;
}

function taskRow(task) {
  const cls = task.status === 'completed' ? 'ok' : task.status === 'failed' ? 'err' : 'warn';
  const url = task.url || (task.result && task.result.url) || '';
  const link = url ? `<a href="${esc(url)}" target="_blank" rel="noopener">abrir</a>` : '<span class="muted">—</span>';
  return `<div class="task-row">
    <span class="id">${esc(task.id)}</span>
    <span>${esc(task.kind || '—')}</span>
    <span><span class="pill ${cls} tiny">${esc(task.status)}</span></span>
    <span class="prompt" title="${esc(task.prompt || '')}">${esc(task.prompt || '—')}</span>
    <span class="result">${link}</span>
    <span class="when">${esc(rel(task.created_at))}</span>
  </div>`;
}

function mediaCard(item) {
  const video = /\.(mp4|webm|mov)$/i.test(item.name);
  const preview = video
    ? `<video src="${esc(item.url)}" muted preload="metadata"></video><div class="play"><span>▶</span></div>`
    : `<img src="${esc(item.url)}" loading="lazy" alt="">`;
  return `<div class="media-card" data-url="${esc(item.url)}" data-type="${video ? 'video' : 'image'}">
    ${preview}
    <div class="overlay"><span>${video ? 'Vídeo' : 'Imagem'}</span><span>${bytes(item.bytes)}</span></div>
  </div>`;
}

function render() {
  const status = state.status;
  if (!status) return;
  const accounts = status.accounts || [];
  const tasks = status.tasks || [];
  const media = status.media || [];
  const security = status.security || {};
  const active = accounts.filter((a) => a.enabled && !a.expired).length;
  const withQuota = accounts.find((a) => a.quota && a.quota.found);
  const quota = withQuota ? withQuota.quota : null;

  $('#version').textContent = 'v' + status.version;
  $('#modePill').textContent = status.mode;
  $('#modePill').className = 'pill tiny ' + (status.mode === 'playwright' ? 'ok' : 'warn');
  $('#heroAccounts').textContent = active;
  $('#heroAccountsLabel').textContent = active === 1 ? 'conta' : 'contas';
  $('#statAccounts').textContent = active;
  $('#statAccountsHint').textContent = accounts.length + ' no total';
  $('#statQuota').textContent = quota && quota.weekly_used_pct != null ? quota.weekly_used_pct + '%' : '—';
  $('#statQuotaHint').textContent = quota && quota.weekly_reset ? 'renova ' + quota.weekly_reset : 'sem leitura';
  $('#statTasks').textContent = tasks.length;
  $('#statTasksHint').textContent = tasks.filter((t) => t.status === 'completed').length + ' concluídas';
  $('#statMedia').textContent = media.length;
  $('#statMediaHint').textContent = media.length ? 'arquivos gerados' : 'nenhuma ainda';

  $('#dashboardAccounts').innerHTML = accounts.length
    ? accounts.slice(0, 3).map((a) => accountCard(a, true)).join('')
    : `<div class="muted small">Nenhuma conta. Importe pela extensão Muse Router Connector.</div>`;
  $('#accountsList').innerHTML = accounts.length
    ? accounts.map((a) => accountCard(a)).join('')
    : `<div class="muted small">Nenhuma conta. Importe pela extensão Muse Router Connector.</div>`;
  $('#recentTasks').innerHTML = tasks.length
    ? tasks.slice(0, 5).map(taskRow).join('')
    : `<div class="muted small">Nenhuma tarefa ainda.</div>`;
  $('#tasksList').innerHTML = tasks.length
    ? tasks.map(taskRow).join('')
    : `<div class="muted small">Nenhuma tarefa ainda.</div>`;
  $('#tasksCount').textContent = tasks.length;

  const filtered = media.filter((m) => {
    if (state.mediaFilter === 'all') return true;
    const video = /\.(mp4|webm|mov)$/i.test(m.name);
    return state.mediaFilter === 'video' ? video : !video;
  });
  $('#mediaGrid').innerHTML = filtered.length
    ? filtered.map(mediaCard).join('')
    : `<div class="muted small">Nenhuma mídia nesse filtro.</div>`;

  $('#apiKeyPill').textContent = security.api_key_enabled ? 'ativada' : 'desativada';
  $('#apiKeyPill').className = 'pill ' + (security.api_key_enabled ? 'ok' : 'warn');
  $('#disableKey').disabled = !security.api_key_enabled;
  if (state.apiKey) {
    $('#apiKeyBox').classList.remove('hidden');
    $('#apiKeyValue').textContent = state.apiKey;
  } else {
    $('#apiKeyBox').classList.add('hidden');
  }
}

async function load() {
  const status = await api('/admin/status');
  state.status = status;
  render();
}

async function loadAudit() {
  const data = await api('/admin/audit');
  const lines = (data.lines || []).map((line) => {
    try {
      const item = JSON.parse(line);
      return `${fmtDate(item.ts)}  ${item.action}${item.detail ? '  ·  ' + item.detail : ''}`;
    } catch (e) {
      return line;
    }
  });
  $('#auditLog').textContent = lines.length ? lines.reverse().join('\n') : 'nenhum evento ainda';
}

async function handleAction(action, id) {
  const account = (state.status.accounts || []).find((a) => a.id === id);
  if (!account) return;
  try {
    if (action === 'renew') {
      const result = await api('/accounts/' + id + '/renew', { method: 'POST' });
      toast('Renovada: ' + (result.status || 'ok'));
    } else if (action === 'quota') {
      const result = await api('/accounts/' + id + '/quota');
      toast(result.ok ? 'Quota atualizada' : 'Quota não encontrada');
    } else if (action === 'probe') {
      await api('/accounts/' + id + '/probe', { method: 'POST' });
      toast('Conta testada com sucesso');
    } else if (action === 'toggle') {
      await api('/accounts/' + id, {
        method: 'PATCH',
        body: JSON.stringify({ enabled: !account.enabled }),
      });
      toast(account.enabled ? 'Conta desativada' : 'Conta ativada');
    } else if (action === 'del') {
      if (!confirm('Excluir a conta ' + account.label + '?')) return;
      await api('/accounts/' + id, { method: 'DELETE' });
      toast('Conta excluída');
    } else if (action === 'proxy') {
      openProxy(account);
      return;
    }
    await load();
  } catch (error) {
    toast(error.message, true);
  }
}

function openProxy(account) {
  state.proxyAccount = account.id;
  $('#proxyInput').value = account.proxy && account.proxy.server ? account.proxy.server : '';
  $('#modalTitle').textContent = 'Proxy · ' + account.label;
  $('#modal').classList.remove('hidden');
  setTimeout(() => $('#proxyInput').focus(), 40);
}

function closeProxy() {
  state.proxyAccount = null;
  $('#modal').classList.add('hidden');
}

async function saveProxy(value) {
  if (!state.proxyAccount) return;
  try {
    await api('/accounts/' + state.proxyAccount, {
      method: 'PATCH',
      body: JSON.stringify(value ? { proxy: value } : { clear_proxy: true }),
    });
    toast(value ? 'Proxy atualizado' : 'Proxy removido');
    closeProxy();
    await load();
  } catch (error) {
    toast(error.message, true);
  }
}

$('#loginForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  $('#loginError').textContent = '';
  try {
    await login($('#password').value);
    $('#password').value = '';
    hideLogin();
    await load();
  } catch (error) {
    $('#loginError').textContent = error.message;
  }
});

$('#logout').addEventListener('click', async () => {
  try { await api('/admin/logout', { method: 'POST' }); } catch (e) { /* ignore */ }
  state.status = null;
  state.apiKey = '';
  showLogin();
});

$('#refresh').addEventListener('click', async () => {
  try { await load(); toast('Atualizado'); } catch (error) { toast(error.message, true); }
});

$('#renewAll').addEventListener('click', async () => {
  try {
    const result = await api('/accounts/renew', { method: 'POST' });
    toast('Contas renovadas: ' + (result.results || []).filter((r) => r.ok).length);
    await load();
  } catch (error) { toast(error.message, true); }
});

$('#generateKey').addEventListener('click', async () => {
  if (!confirm('Gerar uma nova API key? A chave antiga deixa de funcionar imediatamente.')) return;
  try {
    const result = await api('/admin/api-key', {
      method: 'POST',
      body: JSON.stringify({ action: 'generate' }),
    });
    state.apiKey = result.api_key;
    toast('Nova API key gerada. Copie e atualize a extensão.');
    await load();
  } catch (error) { toast(error.message, true); }
});

$('#disableKey').addEventListener('click', async () => {
  if (!confirm('Desativar a API key? O /v1 ficará aberto para quem acessar este endereço.')) return;
  try {
    await api('/admin/api-key', {
      method: 'POST',
      body: JSON.stringify({ action: 'disable' }),
    });
    state.apiKey = '';
    toast('API key desativada');
    await load();
  } catch (error) { toast(error.message, true); }
});

$('#copyKey').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(state.apiKey);
    toast('Chave copiada');
  } catch (e) {
    toast('Não consegui copiar; selecione manualmente.', true);
  }
});

$('#passwordForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  try {
    await api('/admin/password', {
      method: 'POST',
      body: JSON.stringify({
        current: $('#currentPassword').value,
        new: $('#newPassword').value,
      }),
    });
    $('#currentPassword').value = '';
    $('#newPassword').value = '';
    toast('Senha alterada');
  } catch (error) { toast(error.message, true); }
});

$('#proxySave').addEventListener('click', () => saveProxy($('#proxyInput').value.trim()));
$('#proxyClear').addEventListener('click', () => saveProxy(''));
$('#modalClose').addEventListener('click', closeProxy);
$('#modal').addEventListener('click', (event) => {
  if (event.target.id === 'modal') closeProxy();
});

$('#mediaFilter').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-filter]');
  if (!button) return;
  state.mediaFilter = button.dataset.filter;
  $$('#mediaFilter button').forEach((el) => el.classList.toggle('active', el === button));
  render();
});

document.addEventListener('click', async (event) => {
  const nav = event.target.closest('.nav-item[data-view]');
  if (nav) { setView(nav.dataset.view); return; }
  const goto = event.target.closest('[data-goto]');
  if (goto) { setView(goto.dataset.goto); return; }
  const action = event.target.closest('[data-act]');
  if (action) { await handleAction(action.dataset.act, action.dataset.id); return; }
  const media = event.target.closest('.media-card');
  if (media) { window.open(media.dataset.url, '_blank', 'noopener'); }
});

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') closeProxy();
});

(async function boot() {
  try {
    await load();
    hideLogin();
  } catch (error) {
    showLogin();
  }
  setInterval(() => {
    if (!$('#app').classList.contains('hidden')) {
      load().catch(() => {});
    }
  }, 20000);
})();
