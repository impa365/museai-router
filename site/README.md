# Site do Muse Router

Landing page estática do projeto: `https://muserouter.impa365.com`.

> **Não publique este README no servidor.** Ele é documentação do repositório;
> o deploy remove `README.md` da raiz pública.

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
