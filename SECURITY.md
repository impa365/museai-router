# Segurança

## Como reportar

Não abra uma issue pública com cookies, tokens, `vault.json`, senhas ou dados de conta.

Use a aba **Security → Report a vulnerability** do GitHub:

https://github.com/impa365/museai-router/security/advisories/new

Inclua:

- versão do projeto (`/health`);
- sistema operacional e versão do Python;
- passos para reproduzir;
- impacto esperado;
- logs sem credenciais.

## Escopo

- Router FastAPI (`app.py`, `muse_client.py`, `vault.py`).
- Painel admin (`admin.html`, `admin.css`, `admin.js`).
- Extensão Chrome (`extension/`).

## Fora de escopo

- Falhas na plataforma do muse.ai.
- Banimento ou bloqueio de conta por uso de automação.
- Problemas causados por expor o router na internet sem HTTPS, firewall ou API key.
- Engenharia social contra o operador.

## Boas práticas para operadores

- Mantenha o serviço em `127.0.0.1`.
- Se expor, use HTTPS (Caddy/Nginx), API key forte e firewall.
- Ative a API key no painel **Segurança**.
- Restrinja o acesso a `data/` ao usuário do serviço.
- Faça backup do cofre e da chave separadamente.
- Use uma conta secundária no muse.ai.
