# Créditos e contribuições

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
