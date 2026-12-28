# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Ponte de ferramentas (tool calling) entre o protocolo OpenAI e o muse.ai.

O site do muse.ai só recebe e devolve TEXTO. Um agente (OpenCode, Orca,
VSCode...) fala o protocolo OpenAI: manda ``tools`` e espera ``tool_calls``
estruturados. Este módulo é o ÚNICO lugar que conhece o formato intermediário
usado dentro do texto:

    {"museToolCalls": [{"name": "<ferramenta>", "arguments": {...}}]}

Esse envelope nunca chega ao agente. O caminho é:

  agente --tools/messages--> build_instructions / render_* --> texto --> Muse
  Muse --texto--> parse_response --> message_payload / stream_deltas --> agente
                                     (tool_calls + finish_reason="tool_calls")

O Router NÃO executa nada: só transporta o pedido. Quem executa a ferramenta é
o agente, na máquina e no worktree dele.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

ENVELOPE_KEY = "museToolCalls"
# Variações aceitas na leitura (o modelo às vezes troca o nome da chave).
_ENVELOPE_ALIASES = ("museToolCalls", "muse_tool_calls", "toolCalls", "tool_calls")
_TAG_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S | re.I)
_FENCE_BEFORE_RE = re.compile(r"(?:```[\w-]*[ \t]*\n?|(?:^|\n)[ \t]*(?:json|JSON)[ \t]*\n(?:[ \t]*(?:Copy|Copiar)[ \t]*\n)?)\s*$")
_FENCE_AFTER_RE = re.compile(r"^\s*```")
_SMART = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u00a0": " "})


def enabled() -> bool:
    """MUSE_ROUTER_TOOLS=0 desliga a ponte (volta ao comportamento só-texto)."""
    return os.environ.get("MUSE_ROUTER_TOOLS", "1").strip().lower() not in ("0", "false", "off", "no")


def _desc_limit() -> int:
    try:
        return int(os.environ.get("MUSE_ROUTER_TOOL_DESC_CHARS", "1200"))
    except ValueError:
        return 1200


# --------------------------------------------------------------------------
# Entrada: o que o agente declarou
# --------------------------------------------------------------------------
def normalize_tools(tools: Any) -> list[dict[str, Any]]:
    """Aceita o formato OpenAI ({type, function:{...}}) e o formato plano."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        params = fn.get("parameters")
        if params is None:
            params = fn.get("input_schema")
        out.append({
            "name": name,
            "description": str(fn.get("description") or "").strip(),
            "parameters": params if isinstance(params, dict) else {"type": "object", "properties": {}},
        })
    return out


@dataclass
class ToolContext:
    """Resumo de tools / tool_choice / parallel_tool_calls de uma requisição."""
    tools: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "auto"            # auto | none | required
    forced: str | None = None     # nome exigido por tool_choice={"function":{"name":...}}
    parallel: bool = True

    @classmethod
    def from_request(cls, tools: Any, tool_choice: Any = None,
                     parallel_tool_calls: bool | None = None) -> "ToolContext":
        ctx = cls(tools=normalize_tools(tools) if enabled() else [])
        if isinstance(tool_choice, str):
            choice = tool_choice.strip().lower()
            if choice in ("none", "required", "auto"):
                ctx.mode = choice
            elif choice == "any":
                ctx.mode = "required"
        elif isinstance(tool_choice, dict):
            fn = tool_choice.get("function") if isinstance(tool_choice.get("function"), dict) else tool_choice
            name = str(fn.get("name") or "").strip()
            if name:
                ctx.mode, ctx.forced = "required", name
        if parallel_tool_calls is False:
            ctx.parallel = False
        return ctx

    @property
    def active(self) -> bool:
        """Há ferramentas e o cliente permite que o modelo as chame."""
        return bool(self.tools) and self.mode != "none"

    @property
    def names(self) -> list[str]:
        return [t["name"] for t in self.tools]

    def resolve(self, name: str) -> str | None:
        """Nome declarado correspondente (tolera diferença de maiúsculas)."""
        if name in self.names:
            return name
        low = name.lower()
        for known in self.names:
            if known.lower() == low:
                return known
        return None


def _example() -> str:
    return '{"' + ENVELOPE_KEY + '": [{"name": "<nome da ferramenta>", "arguments": {"<parâmetro>": "<valor>"}}]}'


def build_instructions(ctx: ToolContext) -> str:
    """Bloco de texto que apresenta as ferramentas do agente ao Muse."""
    if not ctx.active:
        return ""
    limit = _desc_limit()
    lines = [
        "Ferramentas do cliente:",
        "Você está conectado a um agente de programação que roda na máquina do usuário. "
        "O projeto, os arquivos e o terminal ficam LÁ, não no seu ambiente. "
        "Não use suas ferramentas internas, sua máquina virtual nem caminhos do seu próprio "
        "ambiente (como /home/hatch) para ler, criar, editar ou executar algo deste pedido: "
        "eles não enxergam o projeto do usuário. Para agir, peça uma das ferramentas abaixo; "
        "o agente executa no diretório de trabalho dele e devolve o resultado na mensagem seguinte.",
        "",
        "Para chamar ferramentas, responda com um bloco de código json neste formato exato, "
        "sem nenhum texto depois dele:",
        "```json",
        _example(),
        "```",
        "Regras:",
        "- Use somente os nomes de ferramentas listados abaixo, com \"arguments\" seguindo o schema de cada uma.",
        "- \"arguments\" é sempre um objeto JSON válido (aspas duplas, sem comentários).",
        "- Use os caminhos informados pelo usuário ou pelos resultados das ferramentas; não invente caminhos.",
        "- Não escreva o resultado de uma ferramenta por conta própria: espere o agente devolver.",
        "- Quando não precisar de ferramenta, responda normalmente em texto, sem esse bloco.",
    ]
    if ctx.parallel:
        lines.append("- Você pode pedir várias ferramentas de uma vez, colocando mais itens na lista.")
    else:
        lines.append("- Peça apenas UMA ferramenta por resposta.")
    if ctx.forced:
        lines.append(f"- Nesta resposta você DEVE chamar a ferramenta \"{ctx.forced}\".")
    elif ctx.mode == "required":
        lines.append("- Nesta resposta você DEVE chamar pelo menos uma ferramenta.")
    lines += ["", "Ferramentas disponíveis:"]
    for tool in ctx.tools:
        desc = tool["description"]
        if limit > 0 and len(desc) > limit:
            desc = desc[:limit].rstrip() + " [...]"
        lines.append(f"### {tool['name']}")
        if desc:
            lines.append(desc)
        lines.append("Parâmetros (JSON Schema): " + json.dumps(
            tool["parameters"], ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines)


def reminder(ctx: ToolContext) -> str:
    """Lembrete curto para turnos seguintes de uma conversa já aberta no Muse."""
    if not ctx.active:
        return ""
    text = (
        "(Lembrete: para agir no projeto do usuário, responda só com o bloco json "
        + _example() + " usando uma destas ferramentas: " + ", ".join(ctx.names)
        + ". Não use seu próprio ambiente. Se já terminou, responda em texto.)"
    )
    if ctx.forced:
        text += f" Nesta resposta chame \"{ctx.forced}\"."
    elif ctx.mode == "required":
        text += " Nesta resposta chame pelo menos uma ferramenta."
    return text


# --------------------------------------------------------------------------
# Histórico: tool_calls do assistente e mensagens role="tool" viram texto
# --------------------------------------------------------------------------
def _arguments_object(raw: Any) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None
    return None


def call_name(call: Any) -> str:
    if not isinstance(call, dict):
        return ""
    fn = call.get("function") if isinstance(call.get("function"), dict) else call
    return str(fn.get("name") or "").strip()


def render_assistant_calls(tool_calls: Any) -> str:
    """Chamadas que o assistente já fez, no mesmo envelope que o Muse usa."""
    items: list[dict[str, Any]] = []
    for call in tool_calls or []:
        name = call_name(call)
        if not name:
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else call
        raw = fn.get("arguments")
        args = _arguments_object(raw)
        item: dict[str, Any] = {"name": name, "arguments": args if args is not None else {"_raw": str(raw)}}
        if call.get("id"):
            item = {"id": str(call["id"]), **item}
        items.append(item)
    if not items:
        return ""
    return "```json\n" + json.dumps({ENVELOPE_KEY: items}, ensure_ascii=False) + "\n```"


def render_tool_result(name: str | None, call_id: str | None, content: str) -> str:
    """Resultado que o agente obteve ao executar a ferramenta localmente."""
    head = "Resultado da ferramenta"
    if name:
        head += f" {name}"
    if call_id:
        head += f" (id {call_id})"
    body = content if content.strip() else "(sem saída)"
    return f"[{head}]\n{body}\n[fim do resultado]"


# --------------------------------------------------------------------------
# Saída: texto do Muse -> tool_calls do protocolo OpenAI
# --------------------------------------------------------------------------
@dataclass
class ParsedResponse:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)   # motivos de chamadas descartadas

    @property
    def finish_reason(self) -> str:
        return "tool_calls" if self.tool_calls else "stop"


def new_call_id() -> str:
    return "call_" + uuid.uuid4().hex[:24]


def _find_envelopes(text: str) -> list[tuple[int, int, list[Any]]]:
    """Localiza objetos JSON com a chave do envelope: (início, fim, itens)."""
    decoder = json.JSONDecoder()
    found: list[tuple[int, int, list[Any]]] = []
    pos = 0
    while True:
        hits = [(text.find('"' + key + '"', pos), key) for key in _ENVELOPE_ALIASES]
        hits = [h for h in hits if h[0] >= 0]
        if not hits:
            break
        key_pos, key = min(hits)
        matched = False
        brace = text.rfind("{", pos, key_pos)
        tries = 0
        while brace >= 0 and tries < 4:
            try:
                value, end = decoder.raw_decode(text, brace)
            except ValueError:
                value, end = None, -1
            if isinstance(value, dict) and isinstance(value.get(key), list) and end > key_pos:
                found.append((brace, end, value[key]))
                pos = end
                matched = True
                break
            tries += 1
            brace = text.rfind("{", pos, brace) if brace > pos else -1
        if not matched:
            pos = key_pos + len(key) + 2
    return found


def _strip_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Alarga o trecho para levar junto a cerca ```json ... ``` (ou o rótulo 'json')."""
    before = _FENCE_BEFORE_RE.search(text[:start])
    if before:
        start = before.start()
    after = _FENCE_AFTER_RE.match(text[end:])
    if after:
        end += after.end()
    return start, end


def _extract(text: str) -> tuple[str, list[Any]]:
    spans: list[tuple[int, int]] = []
    items: list[Any] = []
    for start, end, entries in _find_envelopes(text):
        spans.append(_strip_span(text, start, end))
        items.extend(entries)
    for match in _TAG_RE.finditer(text):
        if any(s <= match.start() < e for s, e in spans):
            continue
        try:
            value = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(value, dict):
            spans.append((match.start(), match.end()))
            items.append(value)
    if not spans:
        return text, []
    rest: list[str] = []
    cursor = 0
    for start, end in sorted(spans):
        rest.append(text[cursor:start])
        cursor = max(cursor, end)
    rest.append(text[cursor:])
    return re.sub(r"\n{3,}", "\n\n", "".join(rest)).strip(), items


def parse_response(text: str, ctx: ToolContext) -> ParsedResponse:
    """Converte a resposta em texto do Muse em conteúdo + tool_calls validados.

    Sem ferramentas ativas o texto passa intacto (compatibilidade só-texto).
    """
    text = text or ""
    if not ctx.active:
        return ParsedResponse(content=text)
    content, items = _extract(text)
    if not items:
        # Aspas tipográficas / espaço duro costumam quebrar o JSON renderizado.
        cleaned = text.translate(_SMART)
        if cleaned != text:
            content, items = _extract(cleaned)
    if not items:
        return ParsedResponse(content=text)

    parsed = ParsedResponse(content=content)
    for item in items:
        name = call_name(item)
        if not name:
            parsed.rejected.append("chamada sem nome")
            continue
        known = ctx.resolve(name)
        if not known:
            parsed.rejected.append(f"ferramenta desconhecida: {name}")
            continue
        if ctx.forced and known != ctx.forced:
            parsed.rejected.append(f"ferramenta fora do tool_choice: {known}")
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        raw = next((fn[k] for k in ("arguments", "parameters", "input", "args") if k in fn), None)
        args = _arguments_object(raw)
        if args is None:
            parsed.rejected.append(f"argumentos inválidos para {known}")
            continue
        parsed.tool_calls.append({
            "id": new_call_id(),
            "type": "function",
            "function": {"name": known, "arguments": json.dumps(args, ensure_ascii=False)},
        })
    if not ctx.parallel and len(parsed.tool_calls) > 1:
        parsed.rejected.append("parallel_tool_calls=false: mantida só a primeira chamada")
        parsed.tool_calls = parsed.tool_calls[:1]
    if not parsed.tool_calls and not parsed.content:
        parsed.content = "[muse-router] O modelo pediu uma ferramenta inválida (" + "; ".join(parsed.rejected) + ")."
    return parsed


def message_payload(parsed: ParsedResponse) -> dict[str, Any]:
    """choices[0].message do /v1/chat/completions sem streaming."""
    if not parsed.tool_calls:
        return {"role": "assistant", "content": parsed.content}
    return {
        "role": "assistant",
        "content": parsed.content or None,
        "tool_calls": parsed.tool_calls,
    }


def stream_deltas(parsed: ParsedResponse) -> list[dict[str, Any]]:
    """Valores de choices[0].delta para o streaming (SSE), na ordem de envio.

    Cada chamada vai inteira em um delta, com index, id, type, name e
    arguments — o formato que os clientes OpenAI acumulam por ``index``.
    """
    deltas: list[dict[str, Any]] = []
    if parsed.content:
        deltas.append({"content": parsed.content})
    for index, call in enumerate(parsed.tool_calls):
        deltas.append({"tool_calls": [{"index": index, **call}]})
    return deltas
