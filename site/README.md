# Site do Muse Router

Landing page estática do projeto: `https://muserouter.impa365.com`.

> **Não publique este README no servidor.** Ele é documentação do repositório;
> o deploy remove `README.md` da raiz pública.
>
> **Produção (27/12/2026):** este domínio serve **somente a landing estática**
> (`/health`, `/v1/models` e `/admin` aqui dão 404 de propósito). A API do Muse
> Router fica em host separado, `https://muserouter-api.impa365.com`, com regra
> Traefik própria (serviço `muse_router_api`) e `MUSE_ROUTER_PUBLIC_BASE` apontando
> para esse domínio. Não inclua a regra da API no serviço `muse_router_site`.

## Preview local

```powershell
python -m http.server 4173 --directory site
```

Abra `http://127.0.0.1:4173/`.

## Estrutura

```text
site/
  index.html
  styles.css
  app.js
  assets/
    logo.svg
    logo.png
    donate-qr.png
    screenshots/
```

Tudo é estático. Não há build, Node, telemetria ou dependências externas.
