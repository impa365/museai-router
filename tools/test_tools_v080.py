#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Testes unitários da emulação de tool calling / saída estruturada (v0.8.0).

Sem rede, sem banco, sem Playwright. Uso: python tools/test_tools_v080.py
"""
import json
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

import tooling as T  # noqa: E402


WEATHER = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Clima de uma cidade",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}, "unit": {"type": "string", "enum": ["c", "f"]}},
            "required": ["city"],
            "additionalProperties": False,
        },
    },
}
ECHO = {
    "type": "function",
    "function": {
        "name": "echo",
        "description": "Repete um texto",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
}


def spec_for(tools=None, choice=None, fmt=None, parallel=True, dialect="chat", prefix="call_"):
    return T.make_tool_spec(
        tools if tools is not None else [WEATHER, ECHO],
        choice, fmt, dialect,
        parallel_tool_calls=parallel, id_prefix=prefix,
    )


def teste_normalizacao():
    s = spec_for()
    assert [t["name"] for t in s["tools"]] == ["get_weather", "echo"]
    assert s["tools_active"] and s["tool_choice"]["mode"] == "auto"

    # Responses: ferramenta plana
    resp_tools = [{
        "type": "function", "name": "echo", "description": "d",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    }]
    sr = T.make_tool_spec(resp_tools, "required", None, "responses")
    assert sr["tools"][0]["name"] == "echo" and sr["tool_choice"]["mode"] == "required"

    # Anthropic: input_schema e tool_choice any/tool
    anth_tools = [{
        "name": "echo", "description": "d",
        "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    }]
    sa = T.make_tool_spec(anth_tools, {"type": "any"}, None, "anthropic", id_prefix="toolu_")
    assert sa["tool_choice"]["mode"] == "required" and sa["id_prefix"] == "toolu_"
    sa2 = T.make_tool_spec(anth_tools, {"type": "tool", "name": "echo"}, None, "anthropic")
    assert sa2["tool_choice"] == {"mode": "named", "name": "echo"}
    sa3 = T.make_tool_spec(anth_tools, {"type": "auto", "disable_parallel_tool_use": True}, None, "anthropic")
    assert sa3["parallel_tool_calls"] is False

    # Chat: tool_choice nomeado aninhado e none
    sc = spec_for(choice={"type": "function", "function": {"name": "echo"}})
    assert sc["tool_choice"] == {"mode": "named", "name": "echo"}
    sn = spec_for(choice="none")
    assert sn["tool_choice"]["mode"] == "none" and not sn["tools_active"]
    assert not T.spec_is_active(sn)

    # erros
    for bad in (
        lambda: spec_for(choice={"type": "function", "function": {"name": "inexistente"}}),
        lambda: T.make_tool_spec([{"type": "function", "function": {"name": "x", "parameters": {"type": 12}}}],
                                 None, None, "chat"),
        lambda: spec_for(choice="required", tools=[]),
        lambda: T.make_tool_spec([], None, {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": 1}}}, "chat"),
    ):
        try:
            bad()
            raise AssertionError("deveria recusar")
        except (T.ToolSpecError, T.ResponseFormatError):
            pass

    # response_format nas duas formas
    sf = spec_for(tools=[], fmt={"type": "json_object"})
    assert sf["response_format"] == {"type": "json_object"} and not sf["tools_active"]
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
    sf2 = spec_for(tools=[], fmt={"type": "json_schema", "json_schema": {"name": "out", "schema": schema, "strict": True}})
    assert sf2["response_format"]["type"] == "json_schema" and sf2["response_format"]["schema"] == schema
    sf3 = T.make_tool_spec([], None, {"type": "json_schema", "name": "out", "schema": schema}, "responses")
    assert sf3["response_format"]["name"] == "out"


def teste_parse_e_validacao():
    s = spec_for()
    for text, expected in [
        ('{"tool_calls":[{"name":"echo","arguments":{"text":"oi"}}]}', [("echo", {"text": "oi"})]),
        ('```json\n{"tool_calls":[{"name":"echo","arguments":"{\\"text\\":\\"a\\"}"}]}\n```', [("echo", {"text": "a"})]),
        ('{"name":"echo","arguments":{"text":"b"}}', [("echo", {"text": "b"})]),
        ('[{"name":"echo","arguments":{"text":"c"}}]', [("echo", {"text": "c"})]),
    ]:
        status, parsed = T.parse_tool_attempt(text, s)
        assert status == "ok", (text, status, parsed)
        assert [(c["name"], c["arguments"]) for c in parsed] == expected
        assert T.validate_tool_calls(parsed, s) is None

    assert T.parse_tool_attempt("Olá, tudo bem?", s) == ("none", None)
    status, err = T.parse_tool_attempt('{"tool_calls": [', s)
    assert status == "invalid" and "JSON" in err
    status, err = T.parse_tool_attempt('{"tool_calls":[{"name":"nao_existe","arguments":{}}]}', s)
    assert status == "invalid" and "não declarada" in err
    status, err = T.parse_tool_attempt('{"tool_calls":[{"name":"echo","arguments":"nao-json"}]}', s)
    assert status == "invalid"

    # validação de schema / paralelo / nomeada
    bad_calls = [{"name": "echo", "arguments": {"text": 123}}]
    assert "argumentos inválidos" in (T.validate_tool_calls(bad_calls, s) or "")
    missing = [{"name": "get_weather", "arguments": {}}]
    assert "city" in (T.validate_tool_calls(missing, s) or "")
    extra = [{"name": "echo", "arguments": {"text": "oi", "extra": 1}}]
    assert T.validate_tool_calls(extra, s) is not None
    two = [{"name": "echo", "arguments": {"text": "a"}}, {"name": "echo", "arguments": {"text": "b"}}]
    assert T.validate_tool_calls(two, spec_for(parallel=False)) is not None
    assert T.validate_tool_calls(two, spec_for(parallel=True)) is None
    named = spec_for(choice={"type": "function", "function": {"name": "echo"}})
    assert T.validate_tool_calls(
        [{"name": "get_weather", "arguments": {"city": "X"}}], named,
    ) is not None
    assert T.validate_tool_calls([{"name": "echo", "arguments": {"text": "ok"}}], named) is None

    calls = T.finalize_tool_calls([{"name": "echo", "arguments": {"text": "oi"}}], spec_for())
    assert calls[0]["id"].startswith("call_") and calls[0]["type"] == "function"
    assert json.loads(calls[0]["function"]["arguments"]) == {"text": "oi"}


def teste_json_estruturado():
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "n": {"type": "integer"}},
        "required": ["answer", "n"],
        "additionalProperties": False,
    }
    fmt_schema = T.normalize_response_format({
        "type": "json_schema", "json_schema": {"name": "x", "schema": schema},
    }, "chat")
    ok, canonical, err = T.parse_structured('```json\n{"answer":"sim","n":2}\n```', fmt_schema)
    assert ok and json.loads(canonical) == {"answer": "sim", "n": 2}, (ok, canonical, err)
    ok, _, err = T.parse_structured('{"answer":"sim"}', fmt_schema)
    assert not ok and "n" in err
    ok, _, err = T.parse_structured('{"answer": 1, "n": 2}', fmt_schema)
    assert not ok
    ok, canonical, _ = T.parse_structured('{"x": 1}', {"type": "json_object"})
    assert ok and json.loads(canonical) == {"x": 1}
    ok, _, err = T.parse_structured('[1, 2]', {"type": "json_object"})
    assert not ok
    ok, _, _ = T.parse_structured("texto qualquer", fmt_schema)
    assert not ok

    assert T.is_canned_refusal("I can't help with this request right now.")
    assert T.is_canned_refusal("Desculpe, não posso ajudar com esse pedido agora.")
    assert not T.is_canned_refusal("A ferramenta retornou 25 graus em Paris.")


def _fake_model(sequence):
    calls = []

    class Fake:
        def __init__(self):
            self.i = 0

        def __call__(self, prompt, thread_url, refs, emulation):
            calls.append({
                "prompt": prompt, "thread_url": thread_url,
                "refs": list(refs or []), "attempt": emulation.get("attempt"),
            })
            item = sequence[min(self.i, len(sequence) - 1)]
            self.i += 1
            if isinstance(item, Exception):
                raise item
            return {
                "text": item,
                "thread_url": thread_url or "https://muse.ai/thread/t1",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "cookies": {"hatch_vml": "v"}, "cookies_exp": {"hatch_vml": 1},
            }

    fake = Fake()
    return fake, calls


def teste_execute_emulado():
    s = spec_for()
    fake, calls = _fake_model(['{"tool_calls":[{"name":"echo","arguments":{"text":"oi"}}]}'])
    outcome, result = T.execute_emulated(
        fake, account={}, prompt="diga oi", thread_url=None, references=["ref1"],
        spec=s, turn_text="diga oi",
    )
    assert outcome["kind"] == "tool_calls"
    assert outcome["calls"][0]["function"]["name"] == "echo"
    assert result["text"] == "" and "raw_text" not in result
    assert result["cookies"] == {"hatch_vml": "v"}
    assert result["usage"]["total_tokens"] == 15
    assert len(calls) == 1

    # inválido 1x -> reparo -> válido
    fake, calls = _fake_model([
        '{"tool_calls": [',
        '{"tool_calls":[{"name":"echo","arguments":{"text":"ok"}}]}',
    ])
    outcome, _ = T.execute_emulated(
        fake, account={}, prompt="p", thread_url=None, references=["r"],
        spec=s, turn_text="p",
    )
    assert outcome["kind"] == "tool_calls" and len(calls) == 2
    assert "validação" in calls[1]["prompt"] and calls[1]["attempt"] == 1
    assert calls[0]["refs"] == ["r"] and calls[1]["refs"] == []

    # argumentos inválidos 1x -> reparo -> válido
    fake, calls = _fake_model([
        '{"tool_calls":[{"name":"echo","arguments":{"text":123}}]}',
        '{"tool_calls":[{"name":"echo","arguments":{"text":"ok"}}]}',
    ])
    outcome, _ = T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=s)
    assert outcome["kind"] == "tool_calls" and len(calls) == 2

    # inválido sempre -> EmulationError após 3 tentativas
    fake, calls = _fake_model(['{"tool_calls": ['])
    try:
        T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=s, turn_text="p")
        raise AssertionError("deveria falhar")
    except T.EmulationError:
        pass
    assert len(calls) == T.MAX_REPAIRS + 1
    # texto puro em auto não é erro
    fake, calls = _fake_model(["apenas uma resposta normal"])
    outcome, result = T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=s)
    assert outcome["kind"] == "text" and outcome["text"] == "apenas uma resposta normal"
    assert len(calls) == 1

    # tool_choice required: texto -> reparo -> chamada
    req_spec = spec_for(choice="required")
    fake, calls = _fake_model([
        "texto sem ferramenta",
        '{"tool_calls":[{"name":"echo","arguments":{"text":"x"}}]}',
    ])
    outcome, _ = T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=req_spec)
    assert outcome["kind"] == "tool_calls" and len(calls) == 2
    assert "obrigat" in calls[1]["prompt"].lower()

    # required persistente em texto -> erro
    fake, _ = _fake_model(["só texto"])
    try:
        T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=req_spec)
        raise AssertionError("deveria falhar")
    except T.EmulationError:
        pass

    # nomeada: ferramenta errada -> reparo -> certa
    named = spec_for(choice={"type": "function", "function": {"name": "echo"}})
    fake, calls = _fake_model([
        '{"tool_calls":[{"name":"get_weather","arguments":{"city":"SP"}}]}',
        '{"tool_calls":[{"name":"echo","arguments":{"text":"ok"}}]}',
    ])
    outcome, _ = T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=named)
    assert outcome["calls"][0]["function"]["name"] == "echo" and len(calls) == 2

    # paralelo desligado
    nopar = spec_for(parallel=False)
    fake, calls = _fake_model([
        '{"tool_calls":[{"name":"echo","arguments":{"text":"a"}},{"name":"echo","arguments":{"text":"b"}}]}',
        '{"tool_calls":[{"name":"echo","arguments":{"text":"a"}}]}',
    ])
    outcome, _ = T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=nopar)
    assert len(outcome["calls"]) == 1 and len(calls) == 2

    # response_format json_schema inválido -> reparo -> válido
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
    fmt_spec = spec_for(tools=[], fmt={"type": "json_schema", "name": "resp", "schema": schema})
    fake, calls = _fake_model(['{"answer": 123}', '{"answer": "certo"}'])
    outcome, result = T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=fmt_spec)
    assert outcome["kind"] == "text" and json.loads(outcome["text"]) == {"answer": "certo"}
    assert len(calls) == 2 and "schema" in calls[1]["prompt"].lower()

    # response_format inválido sempre -> erro
    fake, _ = _fake_model(["sem json"])
    try:
        T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=fmt_spec)
        raise AssertionError("deveria falhar")
    except T.EmulationError:
        pass

    # recusa 1x -> retry -> resposta; recusa sempre em auto devolve texto
    fake, calls = _fake_model([
        "Desculpe, não posso ajudar com esse pedido agora.",
        "resposta final",
    ])
    outcome, _ = T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=s)
    assert outcome["text"] == "resposta final" and len(calls) == 2
    fake, calls = _fake_model(["Desculpe, não posso ajudar com esse pedido agora."])
    outcome, _ = T.execute_emulated(fake, account={}, prompt="p", thread_url=None, references=[], spec=s)
    assert outcome["kind"] == "text" and "não posso ajudar" in outcome["text"]
    assert len(calls) == T.MAX_REPAIRS + 1

    # resultado de ferramenta (auto) pode virar texto final
    fake, calls = _fake_model(["A ferramenta retornou 25 graus."])
    outcome, _ = T.execute_emulated(
        fake, account={}, prompt="[Resultado de ferramenta] 25", thread_url=None,
        references=[], spec=s, turn_text="[Resultado de ferramenta] 25", has_tool_result=True,
    )
    assert outcome["kind"] == "text" and len(calls) == 1


def teste_mock_reply():
    s = spec_for()
    emu = {"tools": s["tools"], "tool_choice": s["tool_choice"], "response_format": None,
           "parallel_tool_calls": True, "attempt": 0, "turn_text": '[tool: echo {"text":"oi"}]',
           "has_tool_result": False}
    reply = T.mock_emulated_reply(emu, "p")
    status, parsed = T.parse_tool_attempt(reply, s)
    assert status == "ok" and parsed == [{"name": "echo", "arguments": {"text": "oi"}}]

    emu2 = dict(emu, turn_text="[tool: echo {\"text\":\"a\"}] [tool: echo {\"text\":\"b\"}]")
    status, parsed = T.parse_tool_attempt(T.mock_emulated_reply(emu2, "p"), s)
    assert status == "ok" and len(parsed) == 2

    emu_invalid = dict(emu, turn_text='[invalid-once] [tool: echo {"text":"oi"}]')
    assert T.parse_tool_attempt(T.mock_emulated_reply(emu_invalid, "p"), s)[0] == "invalid"
    emu_invalid["attempt"] = 1
    assert T.parse_tool_attempt(T.mock_emulated_reply(emu_invalid, "p"), s)[0] == "ok"

    # required sem gatilho usa amostra do schema
    req_spec = spec_for(choice="required")
    emu_req = {"tools": req_spec["tools"], "tool_choice": req_spec["tool_choice"],
               "response_format": None, "parallel_tool_calls": True,
               "attempt": 0, "turn_text": "faça algo", "has_tool_result": False}
    status, parsed = T.parse_tool_attempt(T.mock_emulated_reply(emu_req, "p"), req_spec)
    assert status == "ok" and T.validate_tool_calls(parsed, req_spec) is None

    # json schema
    schema = {"type": "object", "properties": {"answer": {"type": "string"}, "n": {"type": "integer"}},
              "required": ["answer", "n"], "additionalProperties": False}
    fmt_spec = spec_for(tools=[], fmt={"type": "json_schema", "name": "r", "schema": schema})
    emu_json = {"tools": [], "tool_choice": {"mode": "none"}, "response_format": fmt_spec["response_format"],
                "parallel_tool_calls": True, "attempt": 0, "turn_text": "responda", "has_tool_result": False}
    ok, canonical, err = T.parse_structured(T.mock_emulated_reply(emu_json, "p"), fmt_spec["response_format"])
    assert ok, err
    emu_bad = dict(emu_json, turn_text="[invalid-json-once]")
    ok, _, _ = T.parse_structured(T.mock_emulated_reply(emu_bad, "p"), fmt_spec["response_format"])
    assert not ok
    emu_bad["attempt"] = 1
    ok, _, _ = T.parse_structured(T.mock_emulated_reply(emu_bad, "p"), fmt_spec["response_format"])
    assert ok


def teste_tolerancia_contribuicao():
    """Tolerâncias de leitura adaptadas da contribuição de primocassiano (PR #2)."""
    s = spec_for()
    for text in (
        '{"toolCalls":[{"name":"echo","arguments":{"text":"a"}}]}',
        '{"museToolCalls":[{"name":"echo","arguments":{"text":"a"}}]}',
        '{"muse_tool_calls":[{"name":"echo","arguments":{"text":"a"}}]}',
    ):
        status, parsed = T.parse_tool_attempt(text, s)
        assert status == "ok", (text, status, parsed)
        assert parsed == [{"name": "echo", "arguments": {"text": "a"}}], parsed

    # aspas tipográficas / espaço duro
    status, parsed = T.parse_tool_attempt(
        '{“tool_calls”:[{“name”:“echo”,“arguments”:{“text”:“oi”}}]}', s,
    )
    assert status == "ok" and parsed == [{"name": "echo", "arguments": {"text": "oi"}}], (status, parsed)

    # tags <tool_call> múltiplas, inclusive chamadas repetidas
    tags = (
        '<tool_call>{"name":"echo","arguments":{"text":"a"}}</tool_call>'
        '<tool_call>{"name":"echo","arguments":{"text":"a"}}</tool_call>'
    )
    status, parsed = T.parse_tool_attempt(tags, s)
    assert status == "ok" and len(parsed) == 2, (status, parsed)

    # nome sem caixa + alias de argumentos (args/input/parameters)
    status, parsed = T.parse_tool_attempt('{"name":"ECHO","args":{"text":"x"}}', s)
    assert status == "ok" and parsed == [{"name": "echo", "arguments": {"text": "x"}}], (status, parsed)
    status, parsed = T.parse_tool_attempt('{"name":"get_weather","parameters":{"city":"Recife"}}', s)
    assert status == "ok" and parsed == [{"name": "get_weather", "arguments": {"city": "Recife"}}]
    status, parsed = T.parse_tool_attempt('{"function":{"name":"Echo","input":{"text":"y"}}}', s)
    assert status == "ok" and parsed == [{"name": "echo", "arguments": {"text": "y"}}]

    # múltiplos objetos avulsos no mesmo texto
    status, parsed = T.parse_tool_attempt(
        '{"name":"echo","arguments":{"text":"a"}} e {"name":"get_weather","arguments":{"city":"SP"}}', s,
    )
    assert status == "ok" and [c["name"] for c in parsed] == ["echo", "get_weather"], parsed

    # JSON estruturado com aspas tipográficas
    ok, canonical, err = T.parse_structured("{“answer”:“sim”,“n”:2}", {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "properties": {"answer": {"type": "string"}, "n": {"type": "integer"}},
            "required": ["answer", "n"],
            "additionalProperties": False,
        },
    })
    assert ok and json.loads(canonical) == {"answer": "sim", "n": 2}, (ok, canonical, err)


if __name__ == "__main__":
    for fn in (teste_normalizacao, teste_parse_e_validacao, teste_json_estruturado,
               teste_execute_emulado, teste_mock_reply, teste_tolerancia_contribuicao):
        fn()
        print("ok", fn.__name__)
    print("todos os testes de tooling 0.8 passaram")
