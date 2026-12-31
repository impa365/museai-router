<p align="center">
  <img src="docs/brand/logo.png" width="96" alt="Muse Router">
</p>

# Muse Router

API local no estilo OpenAI para o **muse.ai**, usando a sessão importada pela extensão **Muse Router Connector** ou conectada diretamente pelo painel no navegador remoto (v0.9.0).

> **Projeto independente, não afiliado ao muse.ai.** A automação usa a interface web e pode violar os Termos de Uso do serviço. Use por sua conta e risco, de preferência com uma conta secundária.

> [!WARNING]
> **🚨 RISCOS**
>
> - ⛔ A conta pode ser suspensa
> - 📜 Pode violar os termos de uso do serviço
> - 🔐 Os cookies de sessão podem expor a conta inteira
>
> **⚠️ ATENÇÃO:** projeto para usar **serviço pago de IA via sessão de navegador**. Não é uma API oficial. Use uma conta secundária e leia o aviso completo em [DISCLAIMER.md](DISCLAIMER.md).

**Site do projeto:** [muserouter.impa365.com](https://muserouter.impa365.com) · **API em produção:** [muserouter-api.impa365.com](https://muserouter-api.impa365.com) (`/v1`, `/admin`, `/health`) · [GitHub](https://github.com/impa365/museai-router) · [WhatsApp](https://chat.whatsapp.com/FZymmIeXUoMKAriCJzUBvD)

> Em produção o site e a API ficam em hosts separados: a landing em `muserouter.impa365.com` é só estática (`/health` lá dá 404) e o router responde em `muserouter-api.impa365.com`.

[![Grupo no WhatsApp](https://img.shields.io/badge/WhatsApp-Muse%20Router%20%7C%20IMPA%20365-25D366?logo=whatsapp&logoColor=white)](https://chat.whatsapp.com/FZymmIeXUoMKAriCJzUBvD)

```text
Extensão (cookies HttpOnly) → POST /connect/muse/cookie → cofre criptografado
Cliente (OpenAI SDK/curl)  → POST /v1/chat/completions → muse.ai (Playwright headless)
```

## Estrutura

```text
museai-router/
  app.py, muse_client.py, vault.py, remote_login.py, admin.html
  requirements.txt
  extension/        # extensão Chrome "Muse Router Connector"
  site/             # landing page estática (muserouter.impa365.com)
  data/             # cofre, cookies e mídia gerada (NÃO versionado)
```

---

## Status

| Parte | Estado |
|---|---|
| Receber cookies da extensão | ✅ pronto (v0.3.1 mostra `__Host-hatch_one_tap`) |
| Conectar conta pelo navegador no painel (login remoto efêmero) | ✅ pronto (v0.9.0): Chromium isolado só no login, screencast JPEG via CDP, mouse/teclado, validação em `/api/session` e cofre |
| Cofre criptografado (Fernet) | ✅ pronto |
| Renovação de sessão via `/api/session` + One-Tap 30d/90d (sem navegador) | ✅ pronto (v0.7.0) |
| `GET /health`, `GET /accounts` | ✅ pronto |
| `GET /v1/models` (inclui `muse-image-2.0` / `muse-video-2.0`) | ✅ pronto |
| `POST /v1/chat/completions` (normal + SSE + imagens no chat) | ✅ funcionando com o muse.ai real |
| `POST /v1/responses` (Codex) | ✅ texto + imagens + tools |
| `POST /v1/messages` (Claude/Anthropic) | ✅ texto + imagens + tools |
| Tool calling (function calling) emulado nos três formatos | ✅ pronto (v0.8.1): `tools`, `tool_choice`, paralelas, `tool_calls`/`tool_use`, `role: tool`/`function_call_output`/`tool_result` |
| `response_format` (`json_object` e `json_schema`) com validação local | ✅ pronto (v0.8.0) |
| `POST /v1/images/generations` + `/v1/images/edits` | ✅ imagem em 1600px, Muse Image 2, múltiplas referências (até 10) |
| `POST /v1/images/tasks` (assíncrono) | ✅ fila + polling |
| `POST /v1/videos` + polling + `/content` | ✅ Muse Video 2: 4–30s, 6 proporções, áudio, edição/continuação |
| Streaming real (deltas do DOM) | ✅ chat, responses e messages |
| Multi-conta + failover + proxy por conta | ✅ |
| API keys por conta/modelo (escopo estrito) | ✅ |
| Sessões → threads do muse.ai (universal) | ✅ |
| Painel admin | ✅ `/admin` com login, CSRF e auditoria |
| API key gerenciável + CORS restrito | ✅ |
| Doação PIX (QR + copia e cola) | ✅ `/donate` |
| Leitura de quota do muse.ai | ✅ `/accounts/{id}/quota` |
| Cliente Playwright (página quente por conta) | ✅ funcionando (adaptado ao muse.ai de dez/2026) |

No modo `mock`, a API responde `"[mock:...] Recebi: ..."` para você testar o fluxo inteiro sem o muse.ai (chat, streaming, responses, messages, tool calling, JSON estruturado, imagens, edições, tarefas e vídeos).

> Parte da lógica foi adaptada do projeto MIT **muse2api** (https://github.com/czg86389-hub/muse2api): renovação via `/api/session`, envio pelo botão real do composer, captura por `hatch-agent-bubble-bg`, polling com Stop, anexos e abertura do viewer para pegar a imagem original.

---

## Screenshots

| Painel | API keys por conta |
|---|---|
| ![Dashboard](docs/screenshots/01-dashboard.png) | ![API keys](docs/screenshots/03-api-keys.png) |

| Contas | Segurança |
|---|---|
| ![Contas](docs/screenshots/02-contas.png) | ![Segurança](docs/screenshots/04-seguranca.png) |

| Galeria | Doação PIX |
|---|---|
| ![Galeria](docs/screenshots/05-galeria.png) | ![Doação PIX](docs/screenshots/06-doacao-pix.png) |

| Login |
|---|
| ![Login](docs/screenshots/07-login.png) |

| Quota no muse.ai |
|---|
| ![Quota](docs/screenshots/08-muse-quota.png) |

---

## 1. Instalar

```powershell
cd museai-router
python -m pip install -r requirements.txt
```

O Playwright já está instalado nesta máquina. Se precisar:

```powershell
python -m playwright install chromium
```

---

## 2. Rodar

### Modo mock (teste da API)

```powershell
$env:MUSE_ROUTER_MODE="mock"
python -m uvicorn app:app --host 127.0.0.1 --port 8787
```

### Modo Playwright (muse.ai real)

```powershell
$env:MUSE_ROUTER_MODE="playwright"
python -m uvicorn app:app --host 127.0.0.1 --port 8787
```

### Com API key

```powershell
$env:MUSE_ROUTER_API_KEY="sk-local-sua-chave"
python -m uvicorn app:app --host 127.0.0.1 --port 8787
```

A extensão tem o campo **API key do router (opcional)**; use a mesma.

---

## 3. Conectar a extensão

1. Rode o router em `http://127.0.0.1:8787`.
2. No popup da extensão, confirme a URL do router.
3. **Testar** → online.
4. **Ler cookies** → sessão encontrada.
5. **Conectar** → o router grava a conta no cofre.
6. Confira:

```powershell
curl http://127.0.0.1:8787/health
curl http://127.0.0.1:8787/accounts
```

### Conectar pelo navegador (v0.9.0)

Não quer instalar a extensão nem abrir o muse.ai no seu navegador? O painel tem
um navegador remoto efêmero:

1. Abra **Painel → Contas → Conectar pelo navegador**.
2. Dê um nome à conta (opcional) e clique em **Abrir navegador**.
3. Entre na sua conta do muse.ai na tela transmitida, usando mouse e teclado.
   Se aparecer captcha ou código, resolva ali mesmo; para colar uma senha do
   gerenciador, use o campo **Colar senha ou código** e clique em **Inserir**.
4. O router detecta a sessão, valida em `/api/session`, grava os cookies
   criptografados no mesmo cofre e fecha o navegador sozinho. Se a detecção
   automática demorar, clique em **Já entrei**.
5. Depois disso a conta funciona em `/v1/*` como qualquer outra, com o mesmo
   Playwright headless de uso diário — a tela de login não aparece mais.

Dá para conectar várias contas assim, uma por vez, sem abrir dezenas de perfis
no navegador local. A extensão **Muse Router Connector** continua igual, e você
pode escolher o método que preferir para cada conta.

**Segurança e limites do login remoto:**

- O navegador do login é um Chromium headless isolado, criado só para aquela
  sessão (vive no máximo 5 minutos) e destruído ao concluir, cancelar, expirar
  ou desligar o router. Apenas uma sessão de login ativa por vez.
- A tela chega ao painel como quadros JPEG via **CDP screencast** (WebSocket);
  se o CDP não entregar quadros, há captura por screenshot como reserva.
- Só aceita navegação em domínios permitidos: `muse.ai`, provedores de login
  (Meta, Google, Apple) e captcha (reCAPTCHA/hCaptcha/Turnstile); `file://` e
  downloads são bloqueados. Pop-ups de OAuth são acompanhados automaticamente.
  Extras podem ser liberados por `MUSE_ROUTER_LOGIN_EXTRA_DOMAINS` (lista
  separada por vírgula, em minúsculas).
- Do cofre só entram cookies de `muse.ai`; cookies de terceiros (ex.: Facebook)
  são descartados. Teclas, senha e texto colado não são registrados em log.
- Ajustes opcionais: `MUSE_ROUTER_LOGIN_TTL_SECONDS` (padrão 300),
  `MUSE_ROUTER_LOGIN_WIDTH`/`MUSE_ROUTER_LOGIN_HEIGHT` (padrão 1280×800),
  `MUSE_ROUTER_LOGIN_URL` (padrão `https://muse.ai/`) e
  `MUSE_ROUTER_LOGIN_ALLOW_HTTP=1` (somente para testes locais).
- A senha digitada trafega pelo seu servidor enquanto a janela está aberta.
  Use somente em instância confiável, de preferência com HTTPS.
- **Passkeys/WebAuthn e chaves físicas** podem não funcionar no navegador
  headless; nesse caso use a extensão. Captchas e 2FA por código funcionam
  porque aparecem na tela transmitida.
- O modal do login é operado por mouse e teclado em desktop; o uso normal do
  router depois do login continua sem interface gráfica.

---

## 4. Testar a API

### Health

```powershell
curl http://127.0.0.1:8787/health
```

### Listar contas

```powershell
curl http://127.0.0.1:8787/accounts
```

### Chat completions

```powershell
curl -X POST http://127.0.0.1:8787/v1/chat/completions `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"muse-spark\",\"messages\":[{\"role\":\"user\",\"content\":\"Responda apenas: teste ok\"}]}'
```

Resposta (real):

```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "choices": [
    { "message": { "role": "assistant", "content": "teste ok" } }
  ],
  "usage": { "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7 }
}
```

### Streaming (SSE)

```powershell
curl -N -X POST http://127.0.0.1:8787/v1/chat/completions `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"muse-spark\",\"stream\":true,\"messages\":[{\"role\":\"user\",\"content\":\"Conte uma frase sobre FastAPI\"}]}'
```

O `usage` é estimado (o muse.ai não devolve contagem de tokens).

### Renovar sessão

```powershell
curl -X POST http://127.0.0.1:8787/accounts/acc_xxx/renew
curl -X POST http://127.0.0.1:8787/accounts/renew
```

O router também renova sozinho em background quando a conta está a menos de 36h de vencer.

### Codex (`/v1/responses`)

```powershell
curl -X POST http://127.0.0.1:8787/v1/responses `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"muse-spark\",\"input\":\"Explique o que é FastAPI em uma frase\"}'
```

Aceita `input` como texto ou lista de itens, `instructions` como system prompt e `stream: true` com os eventos `response.*`.

### Claude/Anthropic (`/v1/messages`)

```powershell
curl -X POST http://127.0.0.1:8787/v1/messages `
  -H "x-api-key: SUA_CHAVE" `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"claude-sonnet-4\",\"max_tokens\":200,\"messages\":[{\"role\":\"user\",\"content\":\"Olá\"}]}'
```

Aceita `x-api-key` ou `Authorization: Bearer`. Também suporta `stream: true` (`message_start`, `content_block_delta`, `message_stop`).

**Imagens no chat (multimodal):** em `/v1/chat/completions`, `/v1/responses` (`input_image`) e `/v1/messages` (bloco `image`), imagens da última mensagem do usuário (`image_url`/base64) são anexadas de verdade no muse.ai. O texto recebe um fallback "Analise a imagem anexada." quando o turno é só imagem.

**Clientes agênticos:** o router suporta **tool calling emulado** nos três formatos (veja abaixo). Se o cliente não enviar `tools` e o pedido for "crie um app", o agente do muse.ai ainda pode tentar criar o app/artefato no canvas da nuvem e devolver apenas um texto ("já está pronto..."), sem criar arquivo na máquina local. Nesse caso, comece a mensagem do usuário com `Responda em texto puro, sem criar aplicativos e sem usar o canvas:` — o modelo tende a devolver o código completo e as instruções para salvar localmente. Com `tools`, as instruções de ferramenta já pedem para não usar o canvas. Se usar um agente dedicado no OpenCode (ex.: `~/.config/opencode/agents/muse.md`), mantenha o prompt de sistema curto e inclua a mesma regra: prompts longos com muitas regras podem fazer o muse.ai voltar ao modo criador de apps (orientação da PR #1, contribuição de `socialafranquiadigital` — veja [CREDITS.md](CREDITS.md)).

### Tool calling (function calling) e saída JSON (`v0.8.1`)

O muse.ai não possui function calling nativo no chat web. O Muse Router **emula** o padrão OpenAI/Anthropic: envia as ferramentas e instruções no prompt, lê a resposta do modelo, valida os argumentos contra o JSON Schema de cada ferramenta e devolve `tool_calls`/`tool_use` no formato padrão. As instruções tratam o modelo como quem conversa com um **agente externo/interlocutor** que possui e executa as ferramentas: o modelo não precisa de acesso nativo nem executa nada — apenas devolve o pedido JSON ao chamador, que executa e devolve o resultado. Se a resposta vier em formato inválido, em texto fora do envelope ou negando acesso à ferramenta, o router faz até **2 reparos** na mesma thread; se ainda falhar, devolve erro `502 emulation_error` (o envelope cru nunca é mostrado ao usuário). Os argumentos e o JSON final são validados localmente com `jsonschema`.

**Formatos aceitos**
- `/v1/chat/completions`: `tools` no formato OpenAI (`{"type":"function","function":{...}}`), `tool_choice` (`"auto"`, `"none"`, `"required"` ou `{"type":"function","function":{"name":"..."}}`), `parallel_tool_calls`, `response_format` (`json_object`/`json_schema`). Resposta com `finish_reason: "tool_calls"` e `message.tool_calls` (`id`, `type`, `function.name`, `function.arguments` em string JSON). Streaming emite `delta.tool_calls` com `index` estável, `finish_reason: "tool_calls"` e `[DONE]`; `stream_options.include_usage` é aceito.
- `/v1/responses`: `tools` plano (`{"type":"function","name":...,"parameters":...}`), `tool_choice`, `parallel_tool_calls`, `text.format` (`json_schema`/`json_object`) ou `response_format`. Devolve itens `function_call` (`id`, `call_id`, `name`, `arguments`) e aceita `function_call`, `function_call_output` e `previous_response_id` no histórico. Streaming emite `response.output_item.added/done`, `response.function_call_arguments.delta/done` e `response.completed`.
- `/v1/messages` (Anthropic): `tools` com `input_schema`, `tool_choice` (`auto`/`any`/`tool`/`none`, com `disable_parallel_tool_use`), blocos `tool_use` em `content` com `stop_reason: "tool_use"` e blocos `tool_result` na mensagem do usuário para continuar. Streaming emite `content_block_start` (`tool_use`), `content_block_delta` (`input_json_delta`) e `message_delta` (`stop_reason: "tool_use"`).
- Continuação: mande a mensagem `assistant` com `tool_calls`/`tool_use` e em seguida `role: "tool"` (Chat), `function_call_output` (Responses) ou `tool_result` (Anthropic) apontando para o `id`/`call_id`. O router continua a mesma thread no muse.ai e envia apenas o novo resultado de ferramenta.
- Chamadas paralelas: o modelo pode devolver várias ferramentas na mesma resposta; os índices do streaming são estáveis (`0, 1, 2...`). Com `parallel_tool_calls: false` (ou `disable_parallel_tool_use: true`) é exigida no máximo uma.
- `response_format`: `{"type":"json_object"}` ou `{"type":"json_schema","json_schema":{"name":"...","schema":{...}}}` (no Responses, `text.format`). O texto final é validado contra o schema; JSON inválido gera reparo e retry até 2 vezes. Quando `tools` e `response_format` coexistem, a chamada de ferramenta tem prioridade; se o modelo responder texto, ele precisa respeitar o JSON.
- Tolerância na leitura (contribuição adaptada de `primocassiano`, PR #2 — veja [CREDITS.md](CREDITS.md)): além de `tool_calls`, o parser aceita `toolCalls`/`museToolCalls`/`muse_tool_calls`, tags `<tool_call>`, aspas tipográficas, nomes sem diferença de caixa e argumentos em `args`/`input`/`parameters`, reduzindo reparos desnecessários. A confirmação de envio no Playwright também ganhou evidência estrutural para prompts longos (catálogos de ferramentas).

**Exemplo Chat Completions (curl)**
```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "muse-spark",
    "messages": [{"role":"user","content":"Que horas são em São Paulo? Use a ferramenta certa."}],
    "tools": [{
      "type":"function",
      "function":{
        "name":"get_time",
        "description":"Retorna a hora atual em uma cidade",
        "parameters":{
          "type":"object",
          "properties":{"timezone":{"type":"string","description":"Ex.: America/Sao_Paulo"}},
          "required":["timezone"],
          "additionalProperties":false
        }
      }
    }],
    "tool_choice": "auto"
  }'
```

A resposta terá `choices[0].finish_reason: "tool_calls"` e `choices[0].message.tool_calls` com `id`, `type: "function"`, `function.name: "get_time"` e `function.arguments` (string JSON). Depois execute a ferramenta localmente e envie o resultado:

```json
{
  "model": "muse-spark",
  "messages": [
    {"role":"user","content":"Que horas são em São Paulo? Use a ferramenta certa."},
    {"role":"assistant","content":null,"tool_calls":[{"id":"call_...","type":"function","function":{"name":"get_time","arguments":"{\"timezone\":\"America/Sao_Paulo\"}"}}]},
    {"role":"tool","tool_call_id":"call_...","name":"get_time","content":"{\"time\":\"14:32\"}"}
  ],
  "tools": [ /* as mesmas ferramentas */ ]
}
```

**Exemplo com o SDK OpenAI (Python)**
```python
from openai import OpenAI
client = OpenAI(base_url="https://muse-router.exemplo.com/v1", api_key="sk-muse-...")

tools = [{
    "type": "function",
    "function": {
        "name": "get_time",
        "description": "Retorna a hora atual em uma cidade",
        "parameters": {
            "type": "object",
            "properties": {"timezone": {"type": "string"}},
            "required": ["timezone"],
            "additionalProperties": False,
        },
    },
}]
messages = [{"role": "user", "content": "Que horas são em São Paulo?"}]
resp = client.chat.completions.create(model="muse-spark", messages=messages, tools=tools)
msg = resp.choices[0].message
if msg.tool_calls:
    messages.append(msg)
    for call in msg.tool_calls:
        result = executar_sua_ferramenta(call.function.name, call.function.arguments)
        messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
    final = client.chat.completions.create(model="muse-spark", messages=messages, tools=tools)
    print(final.choices[0].message.content)
```

**JSON estruturado (curl)**
```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{
    "model":"muse-spark",
    "messages":[{"role":"user","content":"Resuma o clima de hoje em uma frase."}],
    "response_format":{"type":"json_schema","json_schema":{
      "name":"resumo","strict":true,
      "schema":{"type":"object","properties":{"resumo":{"type":"string"}},"required":["resumo"],"additionalProperties":false}
    }}
  }'
```

**Limitações honestas**
- É **emulação por prompt**, não function calling nativo: a qualidade depende da obediência do modelo do muse.ai; por isso há validação local e até 2 reparos.
- Ferramentas nativas/desconhecidas (ex.: `web_search` como tool) são ignoradas; só `function` é emulada. Até 128 ferramentas por pedido.
- No streaming, respostas com `tools` ou `response_format` são **bufferizadas** (precisam ser validadas/reparadas antes de sair); o texto incremental em tempo real continua valendo para conversas sem tools/formato.
- `response_format` garante JSON válido/schema quando o reparo é bem-sucedido; se o modelo falhar 3 vezes, a requisição retorna erro 502 em vez de entregar JSON inválido.
- O contador de `usage` continua estimado (o muse.ai não devolve tokens); chamadas de reparo somam no total.

### Imagens (`/v1/images/generations`)

```powershell
curl -X POST http://127.0.0.1:8787/v1/images/generations `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"muse-image-2.0\",\"prompt\":\"Um cubo azul minimalista\",\"size\":\"1:1\"}'
```

Resposta:

```json
{"created":1796876241,"data":[{"url":"http://127.0.0.1:8787/v1/media/....webp","kind":"image","width":1600,"height":1600}]}
```

- `model`: `muse-image` ou o nome oficial novo `muse-image-2.0` (alias; o site roteia para o Muse Image 2).
- `size`/`aspect_ratio`: `1:1`, `16:9`, `9:16`, `4:3`, `3:4`.
- `response_format: "b64_json"` devolve base64 em vez de URL.
- `images` / `videos` / `audios` / `files` (ou `reference_image`/`image`): até 10 referências, 40 MiB cada (100 MiB no total). URLs, data URLs ou base64; `images` pode misturar tipos (detectados pelo MIME). Imagens acima do orçamento inline do composer (~8 MiB) são recomprimidas para JPEG automaticamente com Pillow. Referências podem ser citadas no prompt como `@Image1`, `@Video1`, `@Audio1` (ou `[Imagem1]` etc. — o router adiciona a legenda de anexos).
- O prompt inclui instrução de entrega direta (sem o assistente parar para perguntar) e proteção contra usar imagens do histórico.
- O router abre o viewer do muse.ai **só dentro do diálogo** para pegar a imagem original (1600px), não o thumbnail de 498px, e ignora imagens já existentes/referências do usuário.

### Edição de imagem (`/v1/images/edits`)

```powershell
curl -X POST http://127.0.0.1:8787/v1/images/edits `
  -F "prompt=Transforme o quadrado em um círculo vermelho" `
  -F "image=@test_ref.png"
```

Também aceita JSON com `images`.

### Vídeos (`/v1/videos`)

```powershell
curl -X POST http://127.0.0.1:8787/v1/videos `
  -H "Content-Type: application/json" `
  -d '{\"prompt\":\"Um barco de papel em um lago ao pôr do sol\",\"duration\":5,\"size\":\"16:9\"}'
```

Resposta imediata: `{"id":"task_...","status":"queued","status_detail":"Aguardando a conta do muse.ai ficar livre"}` (ou `processing`, se a conta já estava livre). Consulte:

```powershell
curl http://127.0.0.1:8787/v1/videos/task_...
curl -L http://127.0.0.1:8787/v1/videos/task_.../content -o video.mp4
```

- `model`: `muse-video` ou o nome oficial novo `muse-video-2.0` (alias; ambos usam o Muse Video 2 do site).
- **Duração: 4–30 segundos** (padrão 6). O Muse Video 2 (Meta, 16/12/2026) gera clipes de até 30s com áudio sincronizado; acima de 30s a tarefa é recusada com `400 muse_video_max_duration` (o assistente do muse.ai perguntaria se pode continuar e a automação ficaria presa). Para um vídeo maior, gere em partes e junte fora do router. O timeout padrão sobe por faixa: 420s (≤12s), 600s (≤20s) e 840s (>20s), ou use `timeout`.
- `aspect_ratio` / `size`: aceita as 6 proporções do Muse Video 2 (`21:9`, `16:9`, `4:3`, `1:1`, `3:4`, `9:16`) ou dimensões `LxA` (ex.: `1280x720`, `1080x1920`), escolhendo a proporção mais próxima.
- `images`, `videos`, `audios`, `files` (ou `reference_image`/`image_url`/`image`): referências em URL/data URL/base64, até 10 no total. `images` pode misturar tipos; o router identifica pelo MIME. Imagens acima do orçamento inline (~8 MiB no composer) são recomprimidas para JPEG antes do upload.
- `video_mode`: `extend` continua do último quadro do vídeo de referência; `edit` modifica o vídeo sem continuar. No modo `edit` o vídeo de referência vai como primeiro anexo. Também dá para escrever a instrução no prompt.
- `resolution` e `size` são pedidos em texto ao muse.ai; o router **não** limita nem reamostra a resolução — ele baixa o arquivo original que o muse.ai entregar.
- A duração real pode variar (pedimos 5s e o muse.ai entregou 10s).
- O vídeo fica em `data/media/` e é servido em `/v1/media/{arquivo}`.
- Tarefas de imagem/vídeo ficam em `queued` esperando a conta livre (até 1h por padrão, `MUSE_ROUTER_MEDIA_QUEUE_SECONDS`). O campo `status_detail` diz o que está acontecendo.

> O mesmo Chromium atende chat, imagem e vídeo, então as requisições são serializadas. Um vídeo em andamento bloqueia chats até terminar. Se todas as contas estiverem ocupadas além da espera, a API responde `429 muse_accounts_busy` com `Retry-After` — não é falta de conta nem erro de resolução.

#### Como o vídeo é detectado (muse.ai pós-16/12/2026)

O muse.ai passou a mostrar o vídeo como um cartão/capa lazy (`data-hatch-video-wrapper`); o `<video>` real só é montado ao abrir o player. O router:

1. aceita `vSrc` de `<video>`, `<source>` e `data-src`, ou link direto `.mp4/.webm/.mov`;
2. quando o anexo é só capa, **abre o viewer** e lê o `<video>` tocável dentro do diálogo (`role=dialog`/`aria-modal`, com `videoWidth/Height` e `duration`), com fallback para a URL do `<video>` do diálogo se o metadata demorar; depois fecha o viewer;
3. captura URLs de vídeo da rede da própria página como última reserva;
4. nunca usa a capa como se fosse o vídeo final; se o viewer falhar 4 vezes seguidas no mesmo cartão, aborta e libera a conta em vez de esperar o timeout inteiro.

Mensagens de status ("vou gerar…", "ficou pronto") não são tratadas como recusa: o router espera o anexo real (até 30s depois de um "ficou pronto") e só falha rápido em recusa explícita, falta de cota (24h/7 dias) ou serviço indisponível. Quando o assistente oferece "usar o canal interno" em vez do MuseGate, o router já autoriza no prompt e clica na opção automaticamente como fallback.

O `status_detail` da tarefa mostra a etapa (`enviando prompt`, `aguardando vídeo`, `abrindo o player do vídeo`, `vídeo detectado`, `baixando arquivo`). Se o tempo esgotar ou o download falhar, o router grava `data/debug/{video|image}_<data>/` com `diagnostico.json`, `tela.png` e `pagina.html` (contém o texto da conversa; fica só no seu computador). O console também registra a cada 15s: anexos, vídeos, previews e URLs de vídeo encontradas.

O avatar do painel de status do muse.ai (`hatch-status-panel` / `avatar-layer`), o vídeo de boas-vindas e qualquer mídia antes da última mensagem do usuário são ignorados. O anexo do chat tem prioridade e, no player, o vídeo do diálogo vence o avatar.

Validação real em 2026-12-12 (versão anterior, UI antiga): pedidos de 5s e 10s em 16:9 entregues em **1280×720, H.264/AAC**. A compatibilidade com o Muse Video 2 / Muse Image 2 (17–25/12/2026) foi adaptada a partir dos mesmos seletores e correções do muse2api upstream; os testes offline/mock cobrem os novos caminhos. Em produção (27/12/2026) chat e imagem (`muse-image-2.0`, 1600×1600 webp) já foram validados com sessão real; o teste real de **vídeo** com a sessão/UI nova ainda está pendente.

### URL pública

Por padrão as URLs de mídia apontam para `http://127.0.0.1:8787`. Se você expuser o router em outro endereço (em produção na Impa, a API fica em `https://muserouter-api.impa365.com`, separada da landing `https://muserouter.impa365.com`):

```powershell
$env:MUSE_ROUTER_PUBLIC_BASE="https://meu-router.exemplo.com"
```

A extensão e o painel devem apontar para o domínio da **API** (não o do site).

### Várias contas

Conecte cada conta pelo navegador do painel (**Contas → Conectar pelo navegador**)
ou importe pela extensão (em janelas/perfis diferentes). O router:

- escolhe a conta usada há mais tempo (LRU);
- mantém uma página quente por conta (até 3 contextos);
- marca a conta como `ok`/`erro` e tenta outra automaticamente se a sessão cair;
- serializa requisições na mesma conta, evitando duas abas na mesma sessão.

Gerenciar uma conta:

```powershell
curl -X PATCH http://127.0.0.1:8787/accounts/acc_xxx `
  -H "Content-Type: application/json" `
  -d '{\"label\":\"muse-2\",\"enabled\":true}'

curl -X PATCH http://127.0.0.1:8787/accounts/acc_xxx `
  -H "Content-Type: application/json" `
  -d '{\"proxy\":\"socks5://usuario:senha@host:1080\"}'

curl -X PATCH http://127.0.0.1:8787/accounts/acc_xxx `
  -H "Content-Type: application/json" `
  -d '{\"clear_proxy\":true}'
```

O proxy vale tanto para o navegador quanto para `/api/session` e `/api/hatch/vm/wake`.

### API keys por conta

Crie em **Painel → API keys**. Cada key escolhe:

- **contas permitidas** (vazio = todas);
- **modelos permitidos**: chat, imagem, vídeo (vazio = todos);
- **limite por dia** (0 = ilimitado);
- **expiração** (opcional).

A key só enxerga as contas escolhidas. Se a conta permitida estiver ocupada, a requisição espera e, se estourar a espera, falha com `429 muse_accounts_busy`; se não houver conta válida, falha com `409 no_muse_account_available`. Em nenhum caso usa outra conta. Se a conta do muse.ai foi reimportada (id novo), a key antiga aponta para um id que não existe mais: o router responde `409 api_key_account_scope_invalid` e basta editar a key no painel. Tarefas de imagem/vídeo também ficam presas à key que as criou.

Variáveis úteis: `MUSE_ROUTER_MAX_VIDEO_SECONDS` (padrão 30), `MUSE_ROUTER_MEDIA_QUEUE_SECONDS` (padrão 3600).

A chave bruta aparece **uma única vez**; o disco guarda só o hash. Se vazar, rotacione.

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer sk-muse-..." \
  -H "Content-Type: application/json" \
  -d '{"model":"muse-spark","messages":[{"role":"user","content":"Olá"}]}'
```

Também aceita `x-api-key: sk-muse-...`.

A chave **master** (Painel → Segurança ou `MUSE_ROUTER_API_KEY`) continua existindo para administração e para a extensão importar cookies. Keys comuns não acessam `/admin/*` nem importam contas.

## Sessões, threads e contexto

O router mapeia **cada sessão do cliente** para um **thread próprio no muse.ai** (`/thread/<uuid>`), preso a uma conta. A conversa continua mesmo com o router reiniciando, porque o vínculo fica em `data/threads.json`.

### Como o cliente manda a sessão (qualquer cliente)

Em ordem de prioridade:

1. **Header** (melhor opção, funciona em qualquer HTTP/SDK):
   `X-Muse-Session`, `X-Session-Id`, `X-Conversation-Id`, `X-Thread-Id`, `X-Client-Session-Id` ou `X-Chat-Id`.
2. **Campo padrão**:
   - Chat Completions: `user` (o router combina com o primeiro prompt).
   - Responses/Anthropic: `metadata.session_id`, `metadata.conversation_id`, `metadata.thread_id`.
   - Responses API: `previous_response_id` (o router lembra a sessão daquela resposta).
3. **Fallback automático**: hash do system prompt + primeira mensagem do usuário (+ `user`, se houver). Funciona para qualquer cliente que manda o **histórico completo** a cada turno — OpenCode, SDKs OpenAI, LangChain, Cline etc. Não precisa de integração específica.

A resposta devolve:

- `X-Muse-Session` — ID de sessão usado (reaproveite nos próximos requests);
- `X-Muse-Thread` — URL do thread no muse.ai;
- `X-Muse-Account` — conta usada.

### Comportamento

- Primeiro request da sessão: cria um thread novo e envia o histórico completo.
- Requests seguintes: navega no mesmo thread e envia **somente o novo turno** (o contexto já está no muse.ai).
- Cliente que manda só a mensagem nova (stateless): continua funcionando se repetir o `X-Muse-Session` retornado.
- Se a primeira mensagem do usuário mudar (conversa nova) no fallback automático, o router cria outro thread.
- Thread fica preso à conta e à API key. Se a conta sumir/desabilitar, retorna `409` em vez de vazar contexto para outra conta.

### Exemplos

**curl / qualquer HTTP:**

```bash
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer sk-muse-..." \
  -H "X-Muse-Session: conversa-123" \
  -H "Content-Type: application/json" \
  -d '{"model":"muse-spark","messages":[{"role":"user","content":"Olá"}]}'
```

**OpenAI SDK (Python):**

```python
from openai import OpenAI
client = OpenAI(
    base_url="http://127.0.0.1:8787/v1",
    api_key="sk-muse-...",
    default_headers={"X-Muse-Session": "conversa-123"},
)
```

**n8n:** use o nó HTTP Request com o header `X-Muse-Session` igual a `{{ $execution.id }}` (um thread por execução) ou `{{ $json.sessionId }}` (um thread por conversa). No nó OpenAI, use o campo **User** como fallback.

**OpenCode / Cline / Codex:** não precisa configurar nada além da base URL e da key. Eles mandam o histórico completo, então o fallback automático separa cada chat. Se dois chats começarem com o mesmo prompt e system, use um header de sessão se o cliente permitir.

**Anthropic:** `"metadata": {"user_id": "conversa-123"}` ou o header `X-Muse-Session`.

**Responses API:** mande `previous_response_id` da resposta anterior; o router reabre o mesmo thread.

### Painel admin

Abra `http://127.0.0.1:8787/admin`.

Na primeira execução o router gera uma senha em `data/admin_password.txt` (ou use `MUSE_ROUTER_ADMIN_PASSWORD`). A sessão é um cookie **HttpOnly + SameSite=Strict** de 12h; as ações exigem o header CSRF `X-Muse-CSRF: 1`.

O painel tem dashboard, contas, tarefas, galeria e segurança. Por ele você renova, testa, lê quota, edita proxy, ativa/desativa, exclui, gera API key e troca a senha.

### Imagem assíncrona

Para prompts longos ou proxies que cortam conexões em ~60s:

```powershell
curl -X POST http://127.0.0.1:8787/v1/images/tasks `
  -H "Content-Type: application/json" `
  -d '{\"prompt\":\"Uma cidade futurista ao anoitecer\",\"size\":\"16:9\"}'

curl http://127.0.0.1:8787/v1/images/tasks/task_...
```

HTTP 202 = aceito. Consulte até `completed` ou `failed`.

### Quota

```powershell
curl http://127.0.0.1:8787/accounts/acc_xxx/quota
```

Resposta:

```json
{
  "ok": true,
  "quota": {
    "plan": "Free plan",
    "weekly_reset": "Dec 11",
    "weekly_used_pct": 61,
    "extra_used_pct": 0,
    "extra_left": "1B tokens left"
  }
}
```

A leitura abre o menu Settings → Settings → Usage em um contexto descartável e fecha tudo ao final. O último resultado fica em cache no painel admin.

### Streaming real

Com `stream: true`, o router lê o DOM a cada ~120ms e envia os deltas conforme o muse.ai escreve. O primeiro delta pode vir grande (o modelo começa a renderizar em blocos), mas os seguintes são incrementais.

---

## 5. Segurança

- Painel com login por senha, cookie **HttpOnly + SameSite=Strict**, CSRF e limite de 5 tentativas por minuto.
- Cabeçalhos de segurança: CSP, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy` e `Permissions-Policy`.
- CORS restrito a extensões (`chrome-extension://`, `moz-extension://`) e `localhost`/`127.0.0.1`.
- `/accounts`, `/admin/*` e ações de manutenção exigem sessão do painel **ou** API key.
- Tool calling e `response_format` são validados localmente contra os JSON Schemas recebidos; o envelope interno de ferramenta nunca é devolvido como texto ao cliente (erro 502 se o modelo não cumprir após 2 reparos). Limite de 128 ferramentas por pedido e 32 chamadas por resposta.
- `/v1/*` exige API key quando ela está ativada. Gere/rotacione em **Painel → Segurança** (master) ou **Painel → API keys** (por conta/modelo). A chave bruta só aparece na criação; o disco guarda o hash.
- Keys comuns têm escopo estrito: se a conta permitida falha, a requisição retorna erro e **não vaza** para outra conta. Elas também não acessam `/admin/*` nem importam cookies.
- Importar cookies (`/connect/muse/cookie`) exige **master key** ou sessão do painel.
- Login remoto (`/admin/login-browser/*`): as rotas HTTP exigem sessão do painel (com CSRF) ou master key; o WebSocket exige cookie de sessão **e** ticket aleatório emitido no início da sessão. O navegador do login aceita só domínios permitidos, bloqueia downloads, não persiste perfil (contexto descartável) e é encerrado ao concluir/cancelar/expirar (TTL padrão de 5 minutos). Só cookies `.muse.ai` são gravados; entradas de mouse/teclado e textos colados nunca são registrados; a auditoria grava apenas início, conclusão, falha, timeout e cancelamento (`login_browser_*`).
- Senha do painel em `data/admin_password.txt` (ou `MUSE_ROUTER_ADMIN_PASSWORD`). Segredo das sessões em `data/.admin_secret`.
- Auditoria de login, renovação, proxy, API key e exclusões em `data/audit.log`.
- O cofre fica em `data/vault.json`, criptografado com Fernet; a chave em `data/.key` (ou `MUSE_ROUTER_KEY`). **Nunca versione** `data/`.
- No Windows, `data/` recebe ACL restrita ao usuário atual (`MUSE_ROUTER_HARDEN_DATA=0` desativa).
- Cookie é a conta inteira. Use `127.0.0.1` ou HTTPS + API key.
- Renovação em duas camadas: o `/api/session` renova o `hatch_vml` (~48h) e acorda a VM; o `hatch_sess` (~30 dias, renovado +30d) e o `__Host-hatch_one_tap` (~90 dias, renovado +90d) são renovados silenciosamente pelo fluxo nativo **One-Tap** (`/api/auth/native/*`) quando entram em janela (15d/30d) ou quando `/api/session` devolve 401. Se o One-Tap for recusado (2FA, token já usado etc.), o router limpa o token e pede reimportação. A validade exibida é o menor entre `hatch_vml` e `hatch_sess`.
- Cookies de handshake do login nativo (`hatch_native_auth_*`, etc.) são descartados e não vão para o cofre.
- TLS usa o armazenamento de certificados do Windows via `truststore` (funciona atrás de proxy corporativo).
- Se for expor na internet: coloque atrás de HTTPS (Caddy/Nginx), mantenha o serviço em `127.0.0.1`, use API key forte e não abra `/admin` sem TLS.
- Use conta secundária para automação; a automação não é oficial e pode violar os termos do muse.ai.

---

## 6. Como funciona o cliente Playwright

1. Um único Chromium headless e uma página "quente" por conta.
2. Cada request confere se a página está pronta (`textarea` + hydration + sem "Connecting..."); redirecionamento para `/login` vira `MuseAuthError`.
3. O texto entra pelo setter nativo do `textarea` (React) e o envio é um clique no botão real do composer (com confirmação por bolha do usuário e reenvio se ficar preso no composer).
4. A resposta é lida dos bubbles `hatch-agent-bubble-bg` depois da última mensagem do usuário, com scroll no container virtualizado. Com Stop visível (busca/raciocínio em várias etapas), o streaming tolera até 90s de silêncio; sem Stop, encerra em ~2s.
5. O fim da geração de mídia é detectado pelo anexo real (e não por "ficou pronto"): claims de conclusão têm carência de 30s; recusa/cota/serviço indisponível falham rápido; opção de "canal interno" é clicada automaticamente; viewer de vídeo/imagem é isolado ao diálogo.
6. Depois da resposta, os cookies rotacionados são lidos do contexto e gravados no cofre (inclusive pelo One-Tap).
7. No modo `mock`, tudo roda offline: chat, streaming, responses, messages, imagens, edições, tarefas e vídeos (arquivos simulados).

O endpoint `POST /accounts/{id}/probe` salva screenshot/HTML da página para depuração.

O login remoto (v0.9.0) é um caminho separado do worker de geração: sobe um
Chromium headless próprio para a sessão de login, transmite a tela por CDP
screencast em JPEG (~10–15 fps) pelo WebSocket do painel e repassa mouse,
roda, teclado e texto colado para a página. Ao detectar `hatch_sess` fora das
rotas de login, valida em `/api/session`, mescla cookies e salva a conta no
cofre; em seguida o contexto, o navegador e o Playwright são encerrados. Pop-ups
de OAuth (ex.: login Google/Meta) viram a página ativa do screencast e a página
anterior é retomada se o pop-up fechar. O teste `tools/test_remote_login.py`
cobre isso com um navegador falso + smoke real do painel no Chromium local.

### Testes

```bash
python tools/test_video_queue.py       # fila, 429/409/401, escopo da key, duração 4–30s
python tools/test_v070.py              # prompts Muse Image/Video 2, refs, One-Tap, mock, classificador de mídia
python tools/test_tools_v080.py        # tool calling: schemas, tool_choice, validação, reparos, JSON Schema, mock
python tools/test_mock_e2e.py          # E2E mock: tools/JSON nos 3 formatos (stream incluso) + rotas antigas
python tools/test_media_detection.py   # detector de vídeo/capa/viewer em DOM de mentira (Playwright)
python tools/test_remote_login.py      # v0.9.0: login remoto (WebSocket, screencast, cofre, auditoria, UI)
python tools/test_send_evidence.py     # confirmação de envio do Playwright (prompts longos; contribuição PR #2)
```

`tools/test_mock_e2e.py` sobe um uvicorn local em `MUSE_ROUTER_DATA_DIR` temporário e cobre
`/health`, conta mock, Chat Completions (tools normal/stream/paralelas/`tool_choice`/role tool/recusa/reparos),
Responses (`function_call`, `function_call_output`, `previous_response_id`, eventos SSE, `text.format`),
Anthropic (`tool_use`, `tool_result`, streaming, `tool_choice`), `response_format` (`json_object`/`json_schema`),
além de imagens/vídeos e rotas antigas. O servidor de teste usa `MUSE_ROUTER_DATA_DIR` para não tocar em `data/`.

---

## Endpoints

| Método | Rota | Auth | O que faz |
|---|---|---|---|
| GET | `/health` | não | status (inclui `version`, `video_max_seconds`, `one_tap_renewal`) |
| POST | `/connect/muse/cookie` | sim* | recebe a sessão da extensão |
| GET | `/accounts` | sessão/API key | lista contas (sem cookies) |
| PATCH | `/accounts/{id}` | sessão/API key | label, enabled e proxy |
| DELETE | `/accounts/{id}` | sessão/API key | remove conta |
| POST | `/accounts/{id}/renew` | sessão/API key | renova sessão/VM sem navegador |
| POST | `/accounts/renew` | sessão/API key | renova todas as contas |
| GET | `/accounts/{id}/quota` | sessão/API key | quota semanal do muse.ai |
| POST | `/accounts/{id}/probe` | sessão/API key | screenshot/HTML no Playwright |
| GET | `/admin` | não | painel web (login na tela) |
| POST | `/admin/login` | não | cria a sessão do painel |
| POST | `/admin/logout` | não | encerra a sessão |
| GET | `/admin/status` | sessão/API key | dados do painel |
| POST | `/admin/password` | sessão/API key | troca a senha |
| POST | `/admin/api-key` | sessão/API key | gera/desativa API key master |
| GET | `/admin/keys` | sessão/API key | lista keys com escopo |
| POST | `/admin/keys` | sessão/API key | cria key por contas/modelos |
| PATCH | `/admin/keys/{id}` | sessão/API key | edita escopo/status |
| POST | `/admin/keys/{id}/rotate` | sessão/API key | rotaciona a chave |
| DELETE | `/admin/keys/{id}` | sessão/API key | remove a key |
| GET | `/admin/audit` | sessão/API key | últimos eventos |
| GET | `/admin/login-browser/sessions` | sessão/API key | sessões de login remoto ativas/recentes |
| POST | `/admin/login-browser/start` | sessão/API key | abre navegador efêmero e devolve ticket do WebSocket |
| POST | `/admin/login-browser/{id}/complete` | sessão/API key | valida e salva a sessão manualmente (“Já entrei”) |
| POST | `/admin/login-browser/{id}/cancel` | sessão/API key | encerra o navegador de login |
| WS | `/admin/login-browser/{id}/ws?ticket=...` | sessão + ticket | quadros JPEG + eventos JSON; recebe mouse/teclado/texto |
| GET | `/donate` | não | página de doação PIX |
| GET | `/donate/info` | não | BR Code PIX (copia e cola) |
| GET | `/donate/qr.svg` | não | QR Code em SVG |
| GET | `/donate/qr.png` | não | QR Code em PNG |
| GET | `/v1/models` | não | modelos (spark, image, image-2.0, video, video-2.0) |
| POST | `/v1/chat/completions` | API key* | chat (normal ou SSE real; imagens; `tools`/`tool_choice`/`response_format`) |
| POST | `/v1/responses` | API key* | Codex/Responses API (texto + imagens + `tools`/`function_call_output`/`text.format`) |
| POST | `/v1/messages` | API key* | Anthropic Messages API (texto + imagens + `tool_use`/`tool_result`) |
| POST | `/v1/images/generations` | API key* | text-to-image |
| POST | `/v1/images/edits` | API key* | image-to-image (multipart/JSON) |
| POST | `/v1/images/tasks` | API key* | fila assíncrona de imagem |
| GET | `/v1/images/tasks/{id}` | API key* | status da imagem |
| POST | `/v1/videos` | API key* | cria tarefa de vídeo |
| GET | `/v1/videos/{id}` | API key* | status da tarefa |
| GET | `/v1/videos/{id}/content` | API key* | baixa o MP4 |
| GET | `/v1/media/{name}` | não | serve imagem/vídeo gerado |

\* `/v1/*` exige API key **somente se ela estiver ativada** (Painel → Segurança). `/accounts` e `/admin/*` sempre exigem sessão do painel ou API key.

---

## Comunidade

Dúvidas, ideias e setups: entra no grupo **Muse Router | IMPA 365** no WhatsApp.

[Entrar no grupo →](https://chat.whatsapp.com/FZymmIeXUoMKAriCJzUBvD)

---

## Doação

Se o projeto te ajudou, você pode apoiar via PIX. O QR já contém a chave; qualquer valor.

![QR Code PIX](docs/donate-qr.png)

**PIX copia e cola:**

```text
00020101021126590014br.gov.bcb.pix0115pix@impa365.com0218DOACAO MUSE ROUTER5204000053039865802BR5907IMPA3656006BRASIL62070503***63049134
```

Com o router rodando, a mesma página fica em `http://127.0.0.1:8787/donate` (QR + botão copiar).

---

## Licença

**AGPL-3.0-or-later** — veja [LICENSE](LICENSE).

A AGPL é copyleft forte: se você modificar o projeto e oferecê-lo como serviço de rede, precisa disponibilizar o código-fonte da sua versão aos usuários. Isso mantém o projeto aberto mesmo quando alguém o usa como SaaS.

Se você precisa de uso fechado, white-label, SLA ou distribuição sem as obrigações da AGPL, existe **licença comercial**: [COMMERCIAL.md](COMMERCIAL.md).

- Contribuições: [CONTRIBUTING.md](CONTRIBUTING.md) (inclui o CLA que permite o modelo dual).
- Créditos e contribuições externas: [CREDITS.md](CREDITS.md) — obrigado a **socialafranquiadigital** (PR #1) pela orientação de clientes agênticos/canvas e a **primocassiano** (PR #2) pelas melhorias de confirmação de envio e tolerância do parser.
- Segurança: [SECURITY.md](SECURITY.md).
- **Aviso de risco e uso:** [DISCLAIMER.md](DISCLAIMER.md).
- O painel mostra o link “Código-fonte · AGPL” no rodapé, cumprindo o espírito da seção 13 da AGPL.
- Projeto independente, **não afiliado ao muse.ai**.
