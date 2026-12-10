#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Router mock para testar a extensão Muse Router Connector.

Não persiste cookies. Só valida o payload e mostra os nomes recebidos.
Uso: python mock_router.py [porta]
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
IMPORTANT = {"hatch_sess", "hatch_gw", "hatch_vml", "hatch_native_auth_device"}


def cors(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
    handler.send_header("Access-Control-Max-Age", "600")


class Handler(BaseHTTPRequestHandler):
    server_version = "MuseRouterMock/0.1"

    def log_message(self, fmt: str, *args) -> None:
        # deixa o terminal limpo; só loga o essencial nos handlers
        return

    def send_json(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        cors(self)
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        cors(self)
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self.send_json(200, {"ok": True, "service": "muse-router-mock", "version": "0.1.0"})
        elif path == "/":
            self.send_json(200, {
                "ok": True,
                "service": "muse-router-mock",
                "endpoints": ["GET /health", "POST /connect/muse/cookie"],
            })
        else:
            self.send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/connect/muse/cookie":
            self.send_json(404, {"ok": False, "error": "not_found"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 2_000_000:
            self.send_json(400, {"ok": False, "error": "body_invalido"})
            return

        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as e:
            self.send_json(400, {"ok": False, "error": "json_invalido: " + str(e)})
            return

        cookies = payload.get("cookies") or []
        names = {c.get("name") for c in cookies if isinstance(c, dict)}
        if "hatch_sess" not in names:
            self.send_json(400, {"ok": False, "error": "hatch_sess ausente"})
            return

        important = sorted(names & IMPORTANT)
        print("\n[connect] sessão recebida")
        print("  cookie_header:", (payload.get("cookie_header") or "")[:60] + "...")
        print("  cookies:", len(cookies), "| importantes:", ", ".join(important) or "(nenhuma)")
        print("  user_agent:", (payload.get("user_agent") or "")[:100])
        print("  capturado em:", payload.get("captured_at"))

        self.send_json(200, {
            "ok": True,
            "account": {
                "label": "Conta de teste (mock)",
                "cookies": len(cookies),
                "important": important,
            },
        })


if __name__ == "__main__":
    print(f"Muse Router mock em http://127.0.0.1:{PORT}")
    print("Endpoints: GET /health | POST /connect/muse/cookie")
    print("Ctrl+C para parar.\n")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
