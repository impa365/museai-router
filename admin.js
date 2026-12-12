/* SPDX-License-Identifier: AGPL-3.0-or-later */
/* Copyright (C) 2026 Impa365 */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const state = {
  status: null,
  keys: [],
  view: 'dashboard',
  mediaFilter: 'all',
  apiKey: '',
  proxyAccount: null,
  keyEdit: null,
  audit: [],
};

const TITLES = {
  dashboard: ['Visão geral', 'Sua API OpenAI para o muse.ai.'],
  accounts: ['Contas', 'Sessões, quotas e proxies isolados.'],
  keys: ['API keys', 'Chaves com escopo de contas e modelos.'],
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
  const avatarIcon = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm0 2c-3.3 0-6 1.8-6 4v2h12v-2c0-2.2-2.7-4-6-4Z"/></svg>';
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
      <div class="avatar">${avatarIcon}</div>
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

function modelLabel(models) {
  if (!models || !models.length) return 'todos';
  return models.map((m) => ({ 'muse-spark': 'chat', 'muse-image': 'imagem', 'muse-video': 'vídeo' }[m] || m)).join(', ');
}

function keyAccountsLabel(key) {
  if (!key.allowed_accounts || !key.allowed_accounts.length) return 'todas';
  const accounts = (state.status && state.status.accounts) || [];
  return key.allowed_accounts.map((id) => {
    const found = accounts.find((a) => a.id === id);
    return found ? found.label : id;
  }).join(', ');
}

function keyCard(key) {
  const enabled = key.enabled !== false;
  const pill = enabled ? '<span class="pill ok">ativa</span>' : '<span class="pill err">desativada</span>';
  const limit = key.rate_limit_per_day ? `${key.usage_count_day || 0}/${key.rate_limit_per_day} hoje` : `${key.use_count || 0} usos`;
  const expiry = key.expires_at ? fmtDate(key.expires_at) : 'nunca';
  return `<article class="key-card">
    <div class="key-head">
      <div class="key-avatar"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 7a4 4 0 1 1-3.4 6.1L5.5 19.2 4 17.7l1.2-1.2-1.5-1.5 1.5-1.5 1.5 1.5 1.1-1.1-1.5-1.5 1.5-1.5 1.5 1.5 1.8-1.8A4 4 0 0 1 15 7Zm0 2.2a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6Z"/></svg></div>
      <div class="key-name">
        <strong>${esc(key.name)}</strong>
        <span>${esc(key.masked || key.prefix || 'sk-muse…')}</span>
      </div>
      ${pill}
    </div>
    <div class="key-meta">
      <div><b>${esc(keyAccountsLabel(key))}</b>contas</div>
      <div><b>${esc(modelLabel(key.models))}</b>modelos</div>
      <div><b>${esc(limit)}</b>uso</div>
      <div><b>${esc(rel(key.last_used_at))}</b>último uso · expira ${esc(expiry)}</div>
    </div>
    <div class="key-actions">
      <button class="btn ghost small" data-key-act="edit" data-id="${esc(key.id)}">Editar</button>
      <button class="btn ghost small" data-key-act="rotate" data-id="${esc(key.id)}">Rotacionar</button>
      <button class="btn ghost small" data-key-act="toggle" data-id="${esc(key.id)}">${enabled ? 'Desativar' : 'Ativar'}</button>
      <button class="btn danger small" data-key-act="delete" data-id="${esc(key.id)}">Excluir</button>
    </div>
  </article>`;
}

function renderKeys() {
  if (!state.keys.length) {
    $('#keysList').innerHTML = '<div class="muted small">Nenhuma API key. Crie uma para dar acesso a alguém.</div>';
    return;
  }
  $('#keysList').innerHTML = state.keys.map(keyCard).join('');
}

function taskRow(task) {
  const cls = task.status === 'completed' ? 'ok' : task.status === 'failed' ? 'err' : 'warn';
  const url = task.url || (task.result && task.result.url) || '';
  const link = url ? `<a href="${esc(url)}" target="_blank" rel="noopener">abrir</a>` : '<span class="muted">—</span>';
  const detalhe = task.error || task.status_detail || '';
  return `<div class="task-row">
    <span class="id">${esc(task.id)}</span>
    <span>${esc(task.kind || '—')}</span>
    <span><span class="pill ${cls} tiny" title="${esc(detalhe)}">${esc(task.status)}</span></span>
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
  $('#threadsCount').textContent = (status.threads_count || 0) === 1
    ? '1 thread'
    : (status.threads_count || 0) + ' threads';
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
  renderKeys();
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
  const [status, keys] = await Promise.all([
    api('/admin/status'),
    api('/admin/keys'),
  ]);
  state.status = status;
  state.keys = keys.keys || [];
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

function buildKeyAccountChecks(selected) {
  const accounts = (state.status && state.status.accounts) || [];
  $('#keyAccounts').innerHTML = accounts.length
    ? accounts.map((a) => `<label class="check">
        <input type="checkbox" value="${esc(a.id)}" ${selected.includes(a.id) ? 'checked' : ''}>
        <span>${esc(a.label)} <small>${esc(a.id)}</small></span>
      </label>`).join('')
    : '<span class="muted small">Nenhuma conta conectada.</span>';
}

function openKeyModal(key) {
  state.keyEdit = key ? key.id : null;
  $('#keyModalTitle').textContent = key ? 'Editar API key' : 'Nova API key';
  $('#keySubmit').textContent = key ? 'Salvar alterações' : 'Criar key';
  $('#keyName').value = key ? key.name : '';
  $('#keyRate').value = key && key.rate_limit_per_day ? key.rate_limit_per_day : 0;
  $('#keyExpires').value = key && key.expires_at
    ? new Date(key.expires_at * 1000).toISOString().slice(0, 10)
    : '';
  buildKeyAccountChecks(key ? (key.allowed_accounts || []) : []);
  $$('#keyModels input').forEach((el) => {
    el.checked = key ? (key.models || []).includes(el.value) : false;
  });
  $('#keyModal').classList.remove('hidden');
  setTimeout(() => $('#keyName').focus(), 50);
}

function closeKeyModal() {
  state.keyEdit = null;
  $('#keyModal').classList.add('hidden');
}

function showRawKey(raw, hint) {
  $('#rawKeyValue').textContent = raw;
  $('#rawKeyHint').textContent = hint || '';
  $('#rawKeyModal').classList.remove('hidden');
}

function closeRawKey() {
  $('#rawKeyModal').classList.add('hidden');
}

async function submitKeyForm(event) {
  event.preventDefault();
  const name = $('#keyName').value.trim();
  if (!name) return;
  const accounts = $$('#keyAccounts input:checked').map((el) => el.value);
  const models = $$('#keyModels input:checked').map((el) => el.value);
  const rate = parseInt($('#keyRate').value || '0', 10) || 0;
  const date = $('#keyExpires').value;
  const expires = date ? Math.floor(new Date(date + 'T23:59:59').getTime() / 1000) : 0;
  try {
    if (state.keyEdit) {
      await api('/admin/keys/' + state.keyEdit, {
        method: 'PATCH',
        body: JSON.stringify({
          name,
          allowed_accounts: accounts,
          models,
          rate_limit_per_day: rate,
          expires_at: expires,
        }),
      });
      closeKeyModal();
      toast('API key atualizada');
      await load();
    } else {
      const result = await api('/admin/keys', {
        method: 'POST',
        body: JSON.stringify({
          name,
          allowed_accounts: accounts,
          models,
          rate_limit_per_day: rate,
          expires_at: expires || null,
        }),
      });
      closeKeyModal();
      showRawKey(result.raw, 'Use em Authorization: Bearer <key> ou x-api-key.');
      toast('API key criada');
      await load();
    }
  } catch (error) {
    toast(error.message, true);
  }
}

async function handleKeyAction(action, id) {
  const key = state.keys.find((item) => item.id === id);
  if (!key) return;
  try {
    if (action === 'edit') {
      openKeyModal(key);
      return;
    }
    if (action === 'rotate') {
      if (!confirm('Rotacionar a key ' + key.name + '? A atual deixa de funcionar.')) return;
      const result = await api('/admin/keys/' + id + '/rotate', { method: 'POST' });
      showRawKey(result.raw, 'A chave anterior foi invalidada.');
      toast('Key rotacionada');
      await load();
      return;
    }
    if (action === 'toggle') {
      await api('/admin/keys/' + id, {
        method: 'PATCH',
        body: JSON.stringify({ enabled: !key.enabled }),
      });
      toast(key.enabled ? 'Key desativada' : 'Key ativada');
      await load();
      return;
    }
    if (action === 'delete') {
      if (!confirm('Excluir a key ' + key.name + '?')) return;
      await api('/admin/keys/' + id, { method: 'DELETE' });
      toast('Key excluída');
      await load();
    }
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

$('#newKey').addEventListener('click', () => openKeyModal(null));
$('#keyForm').addEventListener('submit', submitKeyForm);
$('#keyModalClose').addEventListener('click', closeKeyModal);
$('#keyModal').addEventListener('click', (event) => {
  if (event.target.id === 'keyModal') closeKeyModal();
});
$('#rawKeyClose').addEventListener('click', closeRawKey);
$('#rawKeyModal').addEventListener('click', (event) => {
  if (event.target.id === 'rawKeyModal') closeRawKey();
});
$('#copyRawKey').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText($('#rawKeyValue').textContent);
    toast('API key copiada');
  } catch (e) {
    toast('Não consegui copiar; selecione manualmente.', true);
  }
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
  const keyAction = event.target.closest('[data-key-act]');
  if (keyAction) { await handleKeyAction(keyAction.dataset.keyAct, keyAction.dataset.id); return; }
  const media = event.target.closest('.media-card');
  if (media) { window.open(media.dataset.url, '_blank', 'noopener'); }
});

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    closeProxy();
    closeKeyModal();
    closeRawKey();
  }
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
