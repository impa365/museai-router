#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""E2E em modo mock (v0.8.0): tool calling e JSON nos três formatos + rotas básicas.

Sobe um uvicorn local num diretório de dados temporário; sem rede, sem Playwright.
Uso: python tools/test_mock_e2e.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

RAIZ = Path(__file__).resolve().parent.parent
ECHO_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}
WEATHER_SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}
OUT_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}, "n": {"type": "integer"}},
    "required": ["answer", "n"],
    "additionalProperties": False,
}
CHAT_TOOLS = [
    {"type": "function", "function": {"name": "echo", "description": "Repete texto", "parameters": ECHO_SCHEMA}},
    {"type": "function", "function": {"name": "get_weather", "description": "Clima", "parameters": WEATHER_SCHEMA}},
]
RESP_TOOLS = [
    {"type": "function", "name": "echo", "description": "Repete texto", "parameters": ECHO_SCHEMA},
    {"type": "function", "name": "get_weather", "description": "Clima", "parameters": WEATHER_SCHEMA},
]
ANTH_TOOLS = [
    {"name": "echo", "description": "Repete texto", "input_schema": ECHO_SCHEMA},
    {"name": "get_weather", "description": "Clima", "input_schema": WEATHER_SCHEMA},
]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def parse_sse(text):
    events = []
    data_lines = []
    for line in text.splitlines():
        if line.startswith("event: "):
            events.append({"event": line[7:].strip(), "data": None})
        elif line.startswith("data: "):
            payload = line[6:]
            if payload == "[DONE]":
                events.append({"event": None, "data": "[DONE]"})
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                obj = payload
            if events and events[-1]["data"] is None:
                events[-1]["data"] = obj
            else:
                events.append({"event": None, "data": obj})
    return events


def main():
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    tmp = tempfile.mkdtemp(prefix="muse-router-e2e-")
    env = os.environ.copy()
    env.update({
        "MUSE_ROUTER_MODE": "mock",
        "MUSE_ROUTER_DATA_DIR": tmp,
        "MUSE_ROUTER_ADMIN_PASSWORD": "senha-e2e-123",
        "MUSE_ROUTER_PUBLIC_BASE": base,
    })
    log_path = os.path.join(tmp, "uvicorn.log")
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(RAIZ), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(100):
            try:
                if requests.get(base + "/health", timeout=2).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("uvicorn não subiu")
        h = requests.get(base + "/health").json()
        assert h["version"] == "0.8.0", h

        # conta mock
        r = requests.post(base + "/connect/muse/cookie", json={
            "provider": "muse", "source": "muse-router-connector",
            "cookies": [{"name": "hatch_sess", "value": "mock", "domain": ".muse.ai", "path": "/"}],
        })
        assert r.status_code == 200 and r.json()["ok"], r.text

        # ---------------- Chat Completions ----------------
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark",
            "messages": [{"role": "user", "content": 'use [tool: echo {"text":"oi"}]'}],
            "tools": CHAT_TOOLS,
        })
        assert r.status_code == 200, r.text
        body = r.json()
        ch = body["choices"][0]
        assert ch["finish_reason"] == "tool_calls", body
        assert ch["message"]["content"] is None
        call = ch["message"]["tool_calls"][0]
        assert call["id"].startswith("call_") and call["type"] == "function"
        assert call["function"]["name"] == "echo"
        assert json.loads(call["function"]["arguments"]) == {"text": "oi"}
        assert "tool_calls" not in (ch["message"]["content"] or "")
        call_id = call["id"]

        # follow-up role tool na mesma sessão (X-Muse-Session)
        headers = {"X-Muse-Session": "sess-chat-tools", "Content-Type": "application/json"}
        r1 = requests.post(base + "/v1/chat/completions", headers=headers, json={
            "model": "muse-spark",
            "messages": [{"role": "user", "content": 'use [tool: echo {"text":"oi"}]'}],
            "tools": CHAT_TOOLS,
        })
        assert r1.status_code == 200, r1.text
        c1 = r1.json()["choices"][0]["message"]["tool_calls"][0]
        tid = r1.headers.get("X-Muse-Thread")
        r2 = requests.post(base + "/v1/chat/completions", headers=headers, json={
            "model": "muse-spark",
            "messages": [
                {"role": "user", "content": 'use [tool: echo {"text":"oi"}]'},
                {"role": "assistant", "content": None, "tool_calls": [c1]},
                {"role": "tool", "tool_call_id": c1["id"], "name": "echo", "content": "RESULTADO_42"},
            ],
            "tools": CHAT_TOOLS,
        })
        assert r2.status_code == 200, r2.text
        final2 = r2.json()["choices"][0]
        assert final2["finish_reason"] == "stop"
        assert "RESULTADO_42" in final2["message"]["content"], final2
        assert r2.headers.get("X-Muse-Thread") == tid and tid

        # tool_choice required / named / none
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": "faça"}],
            "tools": CHAT_TOOLS, "tool_choice": "required",
        })
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "tool_calls", r.text
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": "faça"}],
            "tools": CHAT_TOOLS, "tool_choice": {"type": "function", "function": {"name": "get_weather"}},
        })
        assert r.status_code == 200, r.text
        call = r.json()["choices"][0]["message"]["tool_calls"][0]
        assert call["function"]["name"] == "get_weather"
        assert json.loads(call["function"]["arguments"]) == {"city": "mock"}
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": 'use [tool: echo {"text":"oi"}]'}],
            "tools": CHAT_TOOLS, "tool_choice": "none",
        })
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "stop", r.text
        assert "tool_calls" not in r.json()["choices"][0]["message"]

        # paralelas / paralelo desligado
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark",
            "messages": [{"role": "user", "content": '[tool: echo {"text":"a"}] [tool: echo {"text":"b"}]'}],
            "tools": CHAT_TOOLS,
        })
        calls = r.json()["choices"][0]["message"]["tool_calls"]
        assert len(calls) == 2 and calls[0]["id"] != calls[1]["id"], calls
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark",
            "messages": [{"role": "user", "content": '[tool: echo {"text":"a"}] [tool: echo {"text":"b"}]'}],
            "tools": CHAT_TOOLS, "parallel_tool_calls": False,
        })
        calls = r.json()["choices"][0]["message"]["tool_calls"]
        assert len(calls) == 1, calls

        # retry: inválido 1x, args inválidos 1x, recusa 1x, e falha persistente
        for content in (
            '[invalid-once] [tool: echo {"text":"oi"}]',
            '[bad-args-once] [tool: echo {"text":"oi"}]',
            '[refuse-once] [tool: echo {"text":"oi"}]',
        ):
            r = requests.post(base + "/v1/chat/completions", json={
                "model": "muse-spark", "messages": [{"role": "user", "content": content}],
                "tools": CHAT_TOOLS,
            })
            assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "tool_calls", (content, r.text)
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark",
            "messages": [{"role": "user", "content": '[invalid-always] [tool: echo {"text":"oi"}]'}],
            "tools": CHAT_TOOLS,
        })
        assert r.status_code == 502 and "emulation_error" in r.text, r.text
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "[refuse-always] faça"}],
            "tools": CHAT_TOOLS,
        })
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "stop", r.text
        assert "não posso ajudar" in r.json()["choices"][0]["message"]["content"]
        # recusa persistente com tool_choice required -> erro
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "[refuse-always] faça"}],
            "tools": CHAT_TOOLS, "tool_choice": "required",
        })
        assert r.status_code == 502, r.text

        # schema inválido / tool_choice desconhecido -> 400
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": "oi"}],
            "tools": [{"type": "function", "function": {"name": "x", "parameters": {"type": 1}}}],
        })
        assert r.status_code == 400 and "error" in r.json(), r.text
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": "oi"}],
            "tools": CHAT_TOOLS, "tool_choice": {"type": "function", "function": {"name": "nada"}},
        })
        assert r.status_code == 400, r.text

        # streaming tool_calls
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "stream": True,
            "messages": [{"role": "user", "content": '[tool: echo {"text":"stream"}]'}],
            "tools": CHAT_TOOLS,
            "stream_options": {"include_usage": True},
        })
        assert r.status_code == 200, r.text
        events = parse_sse(r.text)
        assert events[-1]["data"] == "[DONE]"
        chunks = [e["data"] for e in events if isinstance(e["data"], dict)]
        tool_chunks = [c for c in chunks if c["choices"] and c["choices"][0]["delta"].get("tool_calls")]
        assert tool_chunks, chunks
        first = tool_chunks[0]["choices"][0]["delta"]["tool_calls"][0]
        assert first["index"] == 0 and first["id"].startswith("call_") and first["function"]["name"] == "echo"
        args = "".join(
            c["choices"][0]["delta"]["tool_calls"][0]["function"].get("arguments", "")
            for c in tool_chunks[1:]
        )
        assert json.loads(args) == {"text": "stream"}, args
        assert any(c["choices"] and c["choices"][0]["finish_reason"] == "tool_calls" for c in chunks)
        assert any(not c["choices"] and c.get("usage") for c in chunks), "include_usage"
        assert not any(
            c["choices"] and c["choices"][0]["delta"].get("content") for c in chunks
        )

        # streaming texto puro com include_usage
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "stream": True,
            "messages": [{"role": "user", "content": "oi"}],
            "stream_options": {"include_usage": True},
        })
        chunks = [e["data"] for e in parse_sse(r.text) if isinstance(e["data"], dict)]
        text_stream = "".join(
            c["choices"][0]["delta"].get("content", "")
            for c in chunks if c["choices"]
        )
        assert "[mock:" in text_stream and any(not c["choices"] and c.get("usage") for c in chunks)

        # response_format json_schema / json_object (normal, streaming e retry)
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": "responda"}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "out", "schema": OUT_SCHEMA, "strict": True,
            }},
        })
        assert r.status_code == 200, r.text
        parsed = json.loads(r.json()["choices"][0]["message"]["content"])
        assert set(parsed) == {"answer", "n"}, parsed
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": "responda"}],
            "response_format": {"type": "json_object"},
        })
        assert r.status_code == 200 and isinstance(json.loads(r.json()["choices"][0]["message"]["content"]), dict)
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": "[invalid-json-always] x"}],
            "response_format": {"type": "json_object"},
        })
        assert r.status_code == 502, r.text
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "stream": True,
            "messages": [{"role": "user", "content": "[invalid-json-once] responda"}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": OUT_SCHEMA}},
        })
        assert r.status_code == 200, r.text
        chunks = [e["data"] for e in parse_sse(r.text) if isinstance(e["data"], dict)]
        text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
        assert set(json.loads(text)) == {"answer", "n"}
        assert not any(e.get("data", {}).get("error") for e in parse_sse(r.text) if isinstance(e.get("data"), dict))

        # ferramentas + response_format no mesmo pedido
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark", "messages": [{"role": "user", "content": "responda"}],
            "tools": CHAT_TOOLS,
            "response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": OUT_SCHEMA}},
        })
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "stop", r.text
        assert set(json.loads(r.json()["choices"][0]["message"]["content"])) == {"answer", "n"}
        r = requests.post(base + "/v1/chat/completions", json={
            "model": "muse-spark",
            "messages": [{"role": "user", "content": '[tool: echo {"text":"combo"}]'}],
            "tools": CHAT_TOOLS,
            "response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": OUT_SCHEMA}},
        })
        assert r.status_code == 200 and r.json()["choices"][0]["finish_reason"] == "tool_calls", r.text

        # ---------------- Responses API ----------------
        r = requests.post(base + "/v1/responses", json={
            "model": "muse-spark", "input": 'use [tool: echo {"text":"resp"}]',
            "tools": RESP_TOOLS,
        })
        assert r.status_code == 200, r.text
        resp_obj = r.json()
        assert resp_obj["output"][0]["type"] == "function_call", resp_obj
        fc = resp_obj["output"][0]
        assert fc["name"] == "echo" and json.loads(fc["arguments"]) == {"text": "resp"}
        assert fc["call_id"].startswith("call_")
        prev_id = resp_obj["id"]

        # previous_response_id + function_call_output
        r = requests.post(base + "/v1/responses", json={
            "model": "muse-spark", "previous_response_id": prev_id,
            "input": [{"type": "function_call_output", "call_id": fc["call_id"], "output": "VALOR_99"}],
            "tools": RESP_TOOLS,
        })
        assert r.status_code == 200, r.text
        out_item = r.json()["output"][0]
        assert out_item["type"] == "message"
        assert "VALOR_99" in out_item["content"][0]["text"], out_item

        # Responses streaming tools
        r = requests.post(base + "/v1/responses", json={
            "model": "muse-spark", "stream": True,
            "input": 'use [tool: echo {"text":"rstream"}]',
            "tools": RESP_TOOLS,
        })
        assert r.status_code == 200, r.text
        events = parse_sse(r.text)
        names = [e["event"] for e in events]
        for needed in (
            "response.created", "response.output_item.added",
            "response.function_call_arguments.delta", "response.function_call_arguments.done",
            "response.output_item.done", "response.completed",
        ):
            assert needed in names, (needed, names)
        deltas = "".join(
            e["data"]["delta"] for e in events
            if e["event"] == "response.function_call_arguments.delta"
        )
        assert json.loads(deltas) == {"text": "rstream"}
        completed = next(e["data"]["response"] for e in events if e["event"] == "response.completed")
        assert completed["output"][0]["type"] == "function_call"

        # Responses json_schema via text.format + streaming
        r = requests.post(base + "/v1/responses", json={
            "model": "muse-spark", "input": "responda",
            "text": {"format": {"type": "json_schema", "name": "out", "schema": OUT_SCHEMA}},
        })
        assert r.status_code == 200, r.text
        assert set(json.loads(r.json()["output"][0]["content"][0]["text"])) == {"answer", "n"}
        r = requests.post(base + "/v1/responses", json={
            "model": "muse-spark", "stream": True, "input": "responda",
            "text": {"format": {"type": "json_schema", "name": "out", "schema": OUT_SCHEMA}},
        })
        events = parse_sse(r.text)
        streamed = "".join(
            e["data"]["delta"] for e in events
            if e["event"] == "response.output_text.delta"
        )
        assert set(json.loads(streamed)) == {"answer", "n"}

        # ---------------- Anthropic /v1/messages ----------------
        r = requests.post(base + "/v1/messages", json={
            "model": "muse-spark", "max_tokens": 200,
            "messages": [{"role": "user", "content": 'use [tool: echo {"text":"anth"}]'}],
            "tools": ANTH_TOOLS,
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["stop_reason"] == "tool_use", body
        block = body["content"][0]
        assert block["type"] == "tool_use" and block["id"].startswith("toolu_")
        assert block["name"] == "echo" and block["input"] == {"text": "anth"}

        # Anthropic tool_result continuação
        headers = {"X-Muse-Session": "sess-anth-tool", "Content-Type": "application/json"}
        r1 = requests.post(base + "/v1/messages", headers=headers, json={
            "model": "muse-spark", "max_tokens": 200,
            "messages": [{"role": "user", "content": 'use [tool: echo {"text":"anth"}]'}],
            "tools": ANTH_TOOLS,
        })
        b1 = r1.json()["content"][0]
        r2 = requests.post(base + "/v1/messages", headers=headers, json={
            "model": "muse-spark", "max_tokens": 200,
            "messages": [
                {"role": "user", "content": 'use [tool: echo {"text":"anth"}]'},
                {"role": "assistant", "content": [b1]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": b1["id"], "content": "RESULT_7"}]},
            ],
            "tools": ANTH_TOOLS,
        })
        assert r2.status_code == 200, r2.text
        b2 = r2.json()
        assert b2["stop_reason"] == "end_turn" and "RESULT_7" in b2["content"][0]["text"], b2

        # Anthropic tool_choice any/tool/none
        r = requests.post(base + "/v1/messages", json={
            "model": "muse-spark", "max_tokens": 100,
            "messages": [{"role": "user", "content": "faça"}],
            "tools": ANTH_TOOLS, "tool_choice": {"type": "any"},
        })
        assert r.json()["stop_reason"] == "tool_use", r.text
        r = requests.post(base + "/v1/messages", json={
            "model": "muse-spark", "max_tokens": 100,
            "messages": [{"role": "user", "content": "faça"}],
            "tools": ANTH_TOOLS, "tool_choice": {"type": "tool", "name": "get_weather"},
        })
        assert r.json()["content"][0]["name"] == "get_weather", r.text
        r = requests.post(base + "/v1/messages", json={
            "model": "muse-spark", "max_tokens": 100,
            "messages": [{"role": "user", "content": 'use [tool: echo {"text":"x"}]'}],
            "tools": ANTH_TOOLS, "tool_choice": {"type": "none"},
        })
        assert r.json()["stop_reason"] == "end_turn", r.text

        # Anthropic streaming tool_use
        r = requests.post(base + "/v1/messages", json={
            "model": "muse-spark", "max_tokens": 100, "stream": True,
            "messages": [{"role": "user", "content": 'use [tool: echo {"text":"as"} ]'}],
            "tools": ANTH_TOOLS,
        })
        assert r.status_code == 200, r.text
        events = parse_sse(r.text)
        names = [e["event"] for e in events]
        assert "message_start" in names and "message_stop" in names, names
        starts = [e["data"] for e in events if e["event"] == "content_block_start"]
        assert starts and starts[0]["content_block"]["type"] == "tool_use"
        partial = "".join(
            e["data"]["delta"]["partial_json"] for e in events
            if e["event"] == "content_block_delta"
        )
        assert json.loads(partial) == {"text": "as"}, partial
        md = next(e["data"] for e in events if e["event"] == "message_delta")
        assert md["delta"]["stop_reason"] == "tool_use"

        # Anthropic json schema (extensão opcional homogênea)
        r = requests.post(base + "/v1/messages", json={
            "model": "muse-spark", "max_tokens": 100,
            "messages": [{"role": "user", "content": "responda"}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": OUT_SCHEMA}},
        })
        assert r.status_code == 200, r.text
        assert set(json.loads(r.json()["content"][0]["text"])) == {"answer", "n"}

        # rotas antigas continuam ok
        r = requests.post(base + "/v1/images/generations", json={"prompt": "cubo"})
        assert r.status_code == 200 and r.json()["data"][0]["url"], r.text
        r = requests.post(base + "/v1/videos", json={"prompt": "barco", "duration": 5})
        assert r.status_code == 200, r.text
        r = requests.post(base + "/v1/videos", json={"prompt": "barco", "duration": 31})
        assert r.status_code == 400, r.text

        print("E2E MOCK v0.8 OK")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
