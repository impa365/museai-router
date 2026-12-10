# -*- coding: utf-8 -*-
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Impa365
"""Geração de BR Code PIX (estático) e QR Code.

O payload segue o padrão EMV® QRCPS-MPM usado pelo Banco Central:
campos TLV, Merchant Account Information com GUI br.gov.bcb.pix e CRC16.
"""
from __future__ import annotations

import io
import os
import unicodedata

import qrcode
import qrcode.image.svg

PIX_KEY = os.environ.get("MUSE_ROUTER_PIX_KEY", "pix@impa365.com").strip()
PIX_NAME = os.environ.get("MUSE_ROUTER_PIX_NAME", "IMPA365").strip()
PIX_CITY = os.environ.get("MUSE_ROUTER_PIX_CITY", "BRASIL").strip()
PIX_DESCRIPTION = os.environ.get(
    "MUSE_ROUTER_PIX_DESCRIPTION", "Doacao Muse Router",
).strip()
PIX_TXID = os.environ.get("MUSE_ROUTER_PIX_TXID", "***").strip() or "***"


def _ascii(value: str, limit: int) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    value = value.encode("ascii", "ignore").decode("ascii")
    value = " ".join(value.upper().split())
    return value[:limit]


def _emv(tag: str, value: str) -> str:
    if len(value) > 99:
        raise ValueError("campo EMV maior que 99 caracteres")
    return f"{tag}{len(value):02d}{value}"


def crc16_ccitt_false(data: str) -> str:
    """CRC16/CCITT-FALSE (poly 0x1021, init 0xFFFF), como o PIX exige."""
    crc = 0xFFFF
    for byte in data.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def build_pix_payload(amount: float | None = None) -> str:
    """Monta o BR Code. Sem amount = doação de valor livre."""
    key = PIX_KEY
    if not key:
        raise ValueError("MUSE_ROUTER_PIX_KEY não configurada")

    name = _ascii(PIX_NAME, 25) or "IMPA365"
    city = _ascii(PIX_CITY, 15) or "BRASIL"
    description = _ascii(PIX_DESCRIPTION, 40)
    txid = _ascii(PIX_TXID, 25) or "***"

    merchant = _emv("00", "br.gov.bcb.pix") + _emv("01", key)
    if description:
        merchant += _emv("02", description)

    payload = (
        _emv("00", "01")          # Payload Format Indicator
        + _emv("01", "11")        # QR estático reutilizável
        + _emv("26", merchant)    # Merchant Account Information
        + _emv("52", "0000")      # Merchant Category Code
        + _emv("53", "986")       # BRL
    )
    if amount is not None:
        value = float(amount)
        if value <= 0:
            raise ValueError("valor deve ser positivo")
        payload += _emv("54", f"{value:.2f}")
    payload += (
        _emv("58", "BR")
        + _emv("59", name)
        + _emv("60", city)
        + _emv("62", _emv("05", txid))
        + "6304"
    )
    return payload + crc16_ccitt_false(payload)


def qr_svg(payload: str, box_size: int = 10) -> bytes:
    image = qrcode.make(
        payload,
        image_factory=qrcode.image.svg.SvgPathImage,
        box_size=box_size,
        border=2,
    )
    buffer = io.BytesIO()
    image.save(buffer)
    return buffer.getvalue()


def qr_png(payload: str, box_size: int = 10) -> bytes:
    image = qrcode.make(payload, box_size=box_size, border=2)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()
