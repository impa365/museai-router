# Muse Router Connector

Extensão Chrome/Edge (MV3) que lê a sessão do **muse.ai** via `chrome.cookies` e envia para o seu **Muse Router**.

> **Por que extensão?** As cookies de sessão do muse.ai (`hatch_sess`, `hatch_gw`, `hatch_vml`, `hatch_native_auth_device`, `__Host-hatch_one_tap`) são **HttpOnly**. Um site/redirect não consegue lê-las; a API `chrome.cookies` da extensão consegue.

---

## 1. Instalar

1. Abra `chrome://extensions`.
2. Ative **Modo do desenvolvedor**.
3. Clique em **Carregar sem compactação**.
4. Selecione a pasta `extension` (dentro do repositório).
5. Fixe o ícone na barra.

Permissões pedidas:

- `cookies` — ler as cookies do `muse.ai`.
- `storage` — salvar a URL/chave do router.
- `https://muse.ai/*` — ler a sessão.
- `http://127.0.0.1/*` e `http://localhost/*` — falar com o router local.
- `https://*/*` (opcional) — se você usar um router HTTPS em outro domínio, a extensão pede permissão na hora.

---

## 2. Testar com o router mock

Em um terminal:

```powershell
cd museai-router\extension
python mock_router.py
```

Saída:

```text
Muse Router mock em http://127.0.0.1:8787
Endpoints: GET /health | POST /connect/muse/cookie
```

No Chrome:

1. Abra `https://muse.ai/` e faça login.
2. Abra o popup da extensão.
3. Confirme a URL `http://127.0.0.1:8787` (na produção Impa, use o domínio da **API**: `https://muserouter-api.impa365.com` e a master key — não o domínio da landing).
4. Clique em **Testar** → deve ficar **online**.
5. Clique em **Ler cookies**.
   - Deve listar `hatch_sess`, `hatch_gw`, `hatch_vml`, `hatch_native_auth_device`, `__Host-hatch_one_tap` (os que existirem), com validade.
   - Se faltar `hatch_sess`, faça login no muse.ai e leia de novo.
6. Clique em **Conectar**.
   - O popup deve mostrar **Conectado: Conta de teste (mock)**.
   - O terminal do mock mostra os nomes das cookies recebidas.

O mock **não salva** os valores das cookies; só valida e mostra os nomes.

---

## 3. Contrato para o Muse Router de verdade

A extensão chama:

### `GET /health`

```json
{ "ok": true, "service": "muse-router", "version": "0.7.0" }
```

### `POST /connect/muse/cookie`

Headers:

```http
Content-Type: application/json
Authorization: Bearer <router_key opcional>
```

Body:

```json
{
  "provider": "muse",
  "source": "muse-router-connector",
  "version": "0.3.1",
  "captured_at": "2026-12-09T18:00:00.000Z",
  "user_agent": "Mozilla/5.0 ...",
  "cookies": [
    {
      "name": "hatch_sess",
      "value": "<valor>",
      "domain": ".muse.ai",
      "path": "/",
      "expirationDate": 1790000000,
      "httpOnly": true,
      "secure": true,
      "sameSite": "lax"
    }
  ],
  "cookie_header": "hatch_sess=<valor>; hatch_gw=<valor>; hatch_vml=<valor>"
}
```

Resposta esperada:

```json
{
  "ok": true,
  "account": {
    "label": "Minha conta Muse",
    "email": "opcional@exemplo.com",
    "plan": "opcional"
  }
}
```

Erros:

```json
{ "ok": false, "error": "hatch_sess ausente" }
```

O router deve:

1. validar a API key (se configurada);
2. validar a sessão (ex.: abrir o muse.ai headless e checar se está logado);
3. guardar as cookies **criptografadas** (AES-GCM ou secret manager), nunca em git/log;
4. associar a sessão a um usuário/conta;
5. retornar 401/`reauth_required` quando o cookie expirar.

---

## 4. Segurança

- **Cookie é a conta inteira.** Quem tiver o `hatch_sess` entra na conta.
- Use um router **seu** e, de preferência, em `127.0.0.1`.
- Em produção, use **HTTPS** e uma **API key** por cliente.
- Não logue valores de cookies; logue só nomes/validade.
- O `hatch_vml` vence em ~48h (o router renova via `/api/session`); o `hatch_sess` em ~30 dias e o `__Host-hatch_one_tap` em ~90 dias (o router renova silenciosamente pelo fluxo One-Tap). Se aparecer `401`, reimporte a sessão pela extensão.
- Use **conta secundária** para testes de automação; automação pode violar os termos do muse.ai.

---

## 5. Próximo passo: Muse Router

O router (FastAPI/Node) vai expor:

- `POST /connect/muse/cookie` — recebe esta extensão.
- `GET /health`
- `GET /v1/models`
- `POST /v1/chat/completions` — OpenAI-compatible.
- `POST /connect/muse/refresh` — reimportar quando expirar.

Por baixo, ele usa um **Playwright headless** com o `storage_state` salvo (sem aba visível) para falar com o muse.ai. A extensão só faz o **login/import**; o router faz as completions.

---

## Arquivos

| Arquivo | O que é |
|---|---|
| `manifest.json` | MV3, permissões de cookies/storage |
| `popup.html` / `popup.css` | UI |
| `popup.js` | lê cookies, testa router, envia sessão |
| `mock_router.py` | router falso para testar hoje |
| `icons/` | ícones |

---

## Licença

AGPL-3.0-or-later. Veja [../LICENSE](../LICENSE). Para uso fechado/SaaS proprietário, veja [../COMMERCIAL.md](../COMMERCIAL.md).
