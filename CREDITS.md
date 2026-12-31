# Créditos e contribuições

## socialafranquiadigital (Jr.Marques_Business) — PR #1

Agradecemos a **socialafranquiadigital**
([@socialafranquiadigital](https://github.com/socialafranquiadigital),
Jr.Marques_Business) pela PR #1 — *"docs: instrução para clientes agênticos
(OpenCode) responderem em texto puro em vez de criar apps no canvas"*.

A contribuição foi incorporada ao `README.md`: quando o cliente não envia
`tools`, o agente do muse.ai pode tentar criar o app no canvas da nuvem e
devolver só um texto de confirmação; para obter código e instruções locais,
comece a mensagem com `Responda em texto puro, sem criar aplicativos e sem usar
o canvas:`. Também mantivemos a observação de que um prompt de sistema por
agente (ex.: `~/.config/opencode/agents/muse.md`) deve ser curto e repetir a
mesma regra — prompts longos com muitas regras fizeram o muse.ai voltar ao modo
criador de apps.

A PR foi aberta em 15/12/2026, antes do suporte a tool calling das versões
0.8.x; o texto foi atualizado para o estado atual (o router já emula
`tools`/`tool_calls` nos três formatos) sem perder a orientação para clientes
que não usam ferramentas.

Obrigado, socialafranquiadigital!

## primocassiano — PR #2 ("Add OpenAI tool-call bridge for local coding agents")

Agradecemos a **primocassiano** ([@primocassiano](https://github.com/primocassiano))
pela contribuição enviada na PR #2, incluindo o relato de validação com OpenCode,
Cline, Orca e Continue.

O que foi incorporado ou adaptado deste repositório a partir dessa contribuição
(com agradecimento explícito no código e neste documento):

- **Confirmação robusta de envio no Playwright** (`muse_client.py`):
  `send_evidence` com evidências `literal`, `normalizado`,
  `estrutural-usuario` e `estrutural-agente` para prompts longos (por exemplo,
  catálogos de ferramentas), campos de diagnóstico do composer no `_POLL_JS`
  (sem registrar o conteúdo do prompt/resposta) e recorte da linha de base do
  agente quando a bolha do usuário não aparece. Ver `tools/test_send_evidence.py`.
- **Leitura mais tolerante do envelope de ferramentas** (`tooling.py`):
  aliases de chave (`toolCalls`, `museToolCalls`, `muse_tool_calls`), múltiplas
  tags `<tool_call>`, normalização de aspas tipográficas/espaço duro, nomes de
  ferramenta sem distinção de caixa e argumentos em `args`/`input`/`parameters`.
  Ver `tools/test_tools_v080.py` (`teste_tolerancia_contribuicao`).

O restante da ponte de tool calling já estava coberto pela implementação
própria do projeto nas versões 0.8.0/0.8.1 (Chat Completions, Responses e
Messages; `tools`, `tool_choice`, chamadas paralelas, `role: tool`,
`response_format`/JSON Schema com validação local, reparos e streaming), por
isso a PR foi adaptada em vez de mesclada como estava (ela era baseada em uma
versão anterior do projeto e conflitava com a `main`).

Obrigado, primocassiano!
