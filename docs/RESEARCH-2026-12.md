# Pesquisa — retomada do Muse Router (dezembro/2026)

Pesquisa feita em 27/12/2026 no repositório, GitHub, projetos relacionados, notícias
públicas e no comportamento atual do muse.ai. Sem credenciais ou dados internos.

## 1. Estado do repositório e da produção

- `impa365/museai-router` estava em `a835c8c` (v0.6.2, 13/12/2026), sem tags/releases.
- 1 fork (`socialafranquiadigital/museai-router`, sem commits à frente) e 1 PR aberto
  (#1, só documentação): orienta clientes agênticos a pedir resposta em texto puro,
  porque o agente do muse.ai tende a criar apps no canvas da nuvem em vez de devolver
  código. O router não expõe `tools`/`tool_calls` nativos.
- `muserouter.impa365.com` (e `muserouter-teste.impa365.com`) servem a landing page
  estática (HTTP 200), mas `/health`, `/v1/models` e `/admin` respondiam 404: só o
  site estático estava publicado; a API (que rodava localmente em `127.0.0.1:8787`)
  não estava atrás do Traefik.
- O diretório `deploy/` foi tirado do Git em `d0671e6` (11/12) a pedido do dono e
  continua no `.gitignore`.

## 2. Projetos relacionados

- **`czg86389-hub/muse2api`** (MIT, ~2,8 mil stars, ~716 forks): origem declarada da
  lógica do Muse Router; é o projeto que mais acompanhou as mudanças do muse.ai.
  Entregas relevantes depois do nosso último commit:
  - v1.6.15 (13/12): renovação **One-Tap** nativa (`/api/auth/native/*`) para
    `hatch_sess` (+30 dias) e `__Host-hatch_one_tap` (+90 dias); o `/api/session` só
    renova `hatch_vml` (~48h). Também corrigiu streaming em múltiplas etapas (Stop
    visível pode ficar até ~90s sem novos deltas) e o cartão de vídeo lazy
    (`data-hatch-video-wrapper`).
  - v1.6.17 (17/12): **Muse Video 2 / Muse Image 2** (lançados pela Meta em
    16/12/2026): vídeo 4–30s, 6 proporções (`21:9`, `16:9`, `4:3`, `1:1`, `3:4`,
    `9:16`), áudio sincronizado, nomes oficiais `muse-image-2.0` / `muse-video-2.0`,
    tags `@Image1`/`@Video1`/`@Audio1`, `video_mode` (`edit`/`extend`).
  - v1.6.18–1.6.20 (17–25/12): correções de robustez em vídeo (bolhas de status
    antes do anexo, claim de "ficou pronto" com carência, cota 24h/7 dias, retries
    de "Still sending", viewer de vídeo só no diálogo), limite inline de ~8 MiB
    para imagens no composer (pré-compressão), viewer de imagem restrito ao diálogo
    (evita devolver imagem de referência) e impressão de erro em vez de esperar o
    timeout inteiro quando o viewer falha várias vezes.
- **`bynne2602/muse2api`** (40 stars, fork mais simples/parado em outubro) e
  **`felipevialcorrea-commits/muserouter`** (router Node inspirado no 9Router com
  engine muse2api embutida, outubro): referências de integração, não são o Muse
  Router da Impa.

## 3. O que mudou no muse.ai

- **13/12/2026**: o chat passou a renderizar vídeo como capa/cartão lazy
  (`data-hatch-video-wrapper`); o `<video>` real só é montado quando o usuário abre
  o player (`role=dialog`). Sem conexão MuseGate, o assistente pergunta se pode
  usar o "canal interno" e espera resposta.
- **16/12/2026**: Meta lançou **Muse Image 2** e **Muse Video 2** (notícias oficiais
  e imprensa). No site, o agente roteia automaticamente; não há seletor de modelo.
  Vídeo: clipes de **4–30s** (antes o limite prático era 60s), áudio sincronizado,
  6 proporções, edição/continuação de um clipe de referência, referências por
  `@Image1`/`@Video1`/`@Audio1`, até ~720p/24fps no fluxo web.
- **Sessão**: `/api/session` responde 401 quando o `hatch_sess` está inválido;
  com `__Host-hatch_one_tap` ainda válido dá para renovar silenciosamente pelo
  One-Tap. O cofre antigo local (3 contas) estava todo com `/api/session` 401 em
  27/12; o primeiro teste One-Tap recuperou uma sessão (status `assigned`,
  `hatch_sess` até 26/01/2027), confirmando que o fluxo atual funciona.
- **Produção**: o problema imediato não era só o frontend: o backend nunca estava
  atrás do Traefik e o código v0.6.2 estava defasado em relação às mudanças de
  13–16/12. O roteiro de correção foi: adaptar seletores/fluxos (vídeo lazy,
  viewer, canal interno, quota/status, imagens 2.0, limite de 8 MiB, One-Tap),
  expor a API sob o mesmo domínio do site e reimportar uma sessão fresca.

## 4. Status da retomada (27/12/2026)

- v0.7.0 publicada em produção atrás do Traefik com **API em host dedicado**:
  `https://muserouter-api.impa365.com` (`/health`, `/v1/*`, `/admin`, etc.).
  O site `https://muserouter.impa365.com` ficou só com a landing estática:
  `/` 200 e `/health`/`/v1/models` 404 de propósito. `MUSE_ROUTER_PUBLIC_BASE`
  aponta para o domínio da API (URLs de mídia).
- Verificado na API: `/health` 200 (`version: "0.7.0"`, `mode: "playwright"`,
  `one_tap_renewal: true`, `video_max_seconds: 30`, `accounts: 2`),
  `/v1/models` 200 com os 5 modelos, `/admin` 200 e `/accounts` 401 sem chave.
- Sessão reimportada pelo Comandante (2 contas: `Muse 4e3163` e `Muse 5eb00a`).
  Testes reais em produção: chat (`muse-spark`) → 200 “teste ok”;
  imagem (`muse-image-2.0`) → 200, **1600×1600 webp**; mídia servida em
  `https://muserouter-api.impa365.com/v1/media/<id>.webp` → 200.
- Pendente: validação real de **vídeo** com a sessão/UI nova (e proxy por conta
  se o servidor for bloqueado por região). A adaptação de código está coberta
  por testes offline e E2E em modo mock.

## 5. v0.8.0/v0.8.1 — tool calling e saída JSON

- Como o muse.ai não tem function calling nativo no chat web, o Muse Router passou
  a **emular** o protocolo público de tools em `/v1/chat/completions`,
  `/v1/responses` e `/v1/messages`: instruções de ferramentas no prompt, envelope
  JSON próprio, validação dos argumentos contra o JSON Schema localmente
  (`jsonschema`), até 2 reparos na mesma thread, `tool_choice`, chamadas
  paralelas, streaming com índices estáveis e continuação por `role: tool`,
  `function_call_output`/`previous_response_id` e `tool_result`.
- `response_format` (`json_object`/`json_schema`) e `text.format` (Responses)
  são validados localmente com reparo/retry; JSON ou envelope inválido nunca é
  devolvido ao cliente (erro 502 `emulation_error` após os reparos).
- **Ajuste da v0.8.1:** a v0.8.0 dizia ao modelo que ele “tinha acesso às
  ferramentas”, e o modelo real recusou (“não tenho acesso à ferramenta”). A
  v0.8.1 enquadra o pedido como protocolo de um **interlocutor/agente externo**
  que executa ferramentas: o modelo não executa nem precisa de acesso nativo,
  apenas devolve o pedido JSON; há exemplo curto de formato e reparo específico
  quando o modelo nega acesso. Validação real do modelo (chat puro pela produção):
  chamada de ferramenta, continuação com resultado, json_schema, `tool_choice`
  nomeada, resposta em texto sem chamada indevida e a suíte
  `deploy/test_tools_prod.py` completa passaram com o código v0.8.1.
- Testes: `tools/test_tools_v080.py` (unitários), `tools/test_mock_e2e.py`
  (E2E mock dos três formatos, streaming e rotas antigas), além dos testes da
  0.7.0. O roteiro de validação real pós-deploy está em
  `deploy/RUNBOOK.md`/`deploy/test_tools_prod.py`.

## 6. v0.9.0 — login remoto pelo painel (navegador efêmero)

- **Problema:** o usuário precisava instalar a extensão, abrir o muse.ai em um
  perfil próprio e importar cookies; conectar várias contas exigia várias
  janelas/perfis no navegador local.
- **Solução:** botão **Contas → Conectar pelo navegador**. O backend abre um
  Chromium headless isolado só para o login (contexto descartável, TTL padrão
  de 300s, uma sessão por vez), transmite a tela por **CDP screencast** em JPEG
  via WebSocket do painel e repassa mouse/roda/teclado/texto colado. Ao
  detectar `hatch_sess` fora das rotas de login, valida em `/api/session`,
  mescla os cookies rotacionados, grava a conta no mesmo cofre Fernet da
  extensão e encerra contexto, navegador e Playwright. O botão **Já entrei**
  força a validação ignorando heurística de URL; se o CDP não entregar quadros,
  há fallback por screenshots.
- **Segurança:** rotas `/admin/login-browser/*` exigem sessão do painel + CSRF
  (ou master key); WebSocket exige cookie de sessão e ticket aleatório emitido
  no início; navegação restrita por allowlist (`muse.ai`, Meta, Google, Apple,
  captcha; extras via `MUSE_ROUTER_LOGIN_EXTRA_DOMAINS`), downloads bloqueados,
  `file://` bloqueado; pop-ups de OAuth acompanhados; só cookies de domínio
  `muse.ai` entram no cofre; entradas e senhas não são logadas; auditoria grava
  `login_browser_start/ok/failed/cancel/timeout`. O modal avisa que a senha
  trafega pelo servidor e recomenda HTTPS; passkeys/chaves físicas ficam para a
  extensão.
- **Arquivos:** `remote_login.py` (novo), `app.py` (`VERSION = "0.9.0"`,
  endpoints HTTP + WebSocket, shutdown encerra sessões), `admin.html/css/js`
  (modal com tela ao vivo, mouse/teclado, colar texto, status/erro, reconexão),
  `deploy/Dockerfile` copia `remote_login.py` (tag 0.9.0).
- **Testes:** `tools/test_remote_login.py` sobe o app real em modo mock com
  `tools/fake_login_runner.py` (navegador falso, `renew_session` falso):
  autenticação/CSRF/ticket, rejeição de WebSocket inválido, quadro JPEG,
  clamps de mouse, atalhos com `code` vs `insert_text`, fluxo completo até o
  cofre (sem cookie de Facebook), limpeza do navegador, auditoria sem senha,
  cancelamento, sessão única, além de smoke da UI no Chromium local
  (Playwright). Suíte 0.8/0.7 e E2E mock continuam passando. Screencast real
  em Chromium headless foi verificado à parte (4 quadros JPEG em ~1s).

## 7. Fontes

- GitHub: `impa365/museai-router` (repo, PR/fork), `czg86389-hub/muse2api`
  (commits, issues e PRs de 13–26/12/2026), `bynne2602/muse2api`,
  `felipevialcorrea-commits/muserouter`.
- Público: anúncios da Meta de 16/12/2026 sobre Muse Image 2 / Muse Video 2,
  cobertura de imprensa e guias de uso do Muse (limite de 30s por clipe, 6
  proporções, referências e edição).
- Verificação direta: HTTP em `muse.ai` (`/` 200, `/api/session` 401 sem sessão) e
  no site `muserouter.impa365.com` (landing 200; `/health`, `/v1/models`, `/admin`
  404 antes da correção de produção).
