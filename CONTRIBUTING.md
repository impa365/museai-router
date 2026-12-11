# Contribuindo

Obrigado por querer contribuir. O projeto é aberto, mas mantém um modelo **dual license**: AGPL-3.0 para a comunidade e licença comercial para quem precisa de uso fechado.

## Comunidade

Dúvidas rápidas, ideias e conversa com outros usuários: [grupo **Muse Router | IMPA 365** no WhatsApp](https://chat.whatsapp.com/FZymmIeXUoMKAriCJzUBvD).

## Antes de abrir um PR

1. Abra uma issue descrevendo o problema ou a ideia.
2. Rode os testes locais:
   ```powershell
   python -m py_compile app.py muse_client.py vault.py
   ```
3. **Nunca** commite `data/`, cookies, chaves, `vault.json`, `.env` ou logs.
4. Mantenha o estilo e os comentários em português quando o arquivo já estiver em português.

## Licença das contribuições (CLA)

Ao enviar um pull request, você concorda que:

1. Você tem o direito de enviar aquele código.
2. Você mantém o copyright da sua contribuição.
3. Você concede à **Impa365** uma licença mundial, perpétua, irrevogável, gratuita, não exclusiva e sublicenciável para usar, reproduzir, modificar, distribuir e **relicenciar** sua contribuição sob a AGPL-3.0-or-later e/ou uma licença comercial.

Isso é o que permite o projeto continuar aberto e, ao mesmo tempo, oferecer uma licença comercial sem depender de todos os contribuidores.

Se você não concorda com esses termos, não envie o PR.
