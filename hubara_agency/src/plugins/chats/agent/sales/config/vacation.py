"""Modo vacaciones: el aviso que recibe quien escribe mientras la tienda está cerrada.

``VACATION_UNTIL`` (AAAA-MM-DD, el día en que la tienda vuelve) y
``VACATION_MESSAGE`` (el texto; ``{fecha}`` se cambia por ese día) nacen en
Terraform por tenant (``tenants.<t>.vacation``, ``modules/vacation-config``).
Con una fecha futura, el ingest contesta el aviso y no despierta al bot; al
llegar el día (hora de la tienda) se apaga solo y el bot vuelve a vender.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import date, datetime
from zoneinfo import ZoneInfo

import structlog

from src.sdk.runtime import is_placeholder

logger = structlog.get_logger()

UNTIL_ENV = "VACATION_UNTIL"
MESSAGE_ENV = "VACATION_MESSAGE"

_SHOP_TZ = ZoneInfo("America/Bogota")
_MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)


def vacation_notice(now_ms: int, env: Mapping[str, str] | None = None) -> str | None:
    """El aviso de vacaciones de hoy, o ``None`` si la tienda está abierta.

    Una fecha que no se entiende o un texto vacío no cierran la tienda: el bot
    sigue vendiendo y queda un error en el log."""
    source = os.environ if env is None else env
    until, message = _value(source, UNTIL_ENV), _value(source, MESSAGE_ENV)
    if until is None:
        return None
    try:
        back = date.fromisoformat(until)
    except ValueError:
        logger.error("vacation_until_invalid", value=until[:40])
        return None
    if message is None:
        logger.error("vacation_message_missing")
        return None
    if datetime.fromtimestamp(now_ms / 1000, _SHOP_TZ).date() >= back:
        return None
    return message.replace("{fecha}", f"{back.day} de {_MONTHS[back.month - 1]} de {back.year}")


def _value(env: Mapping[str, str], key: str) -> str | None:
    raw = (env.get(key) or "").strip()
    return None if not raw or raw == "off" or is_placeholder(raw) else raw
