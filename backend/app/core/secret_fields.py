"""
Cifrado de campos sensibles dentro de valores JSON de la tabla `configuracion`.

Los valores cifrados llevan el prefijo `enc:v1:`. Los valores sin prefijo se leen tal cual
y se cifran al guardar o durante el arranque.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Iterable

from app.core.crypto import decrypt_value, encrypt_value

logger = logging.getLogger(__name__)

PREFIX = "enc:v1:"

AI_SECRET_FIELDS = ("openrouter_api_key",)
INFORME_PAGOS_SECRET_FIELDS = (
    "google_credentials_json",
    "google_oauth_client_secret",
    "google_oauth_refresh_token",
)
GMAIL_TOKEN_SECRET_FIELDS = ("refresh_token", "token", "access_token", "client_secret")

CONFIG_SECRET_FIELDS = {
    "configuracion_ai": AI_SECRET_FIELDS,
    "informe_pagos_config": INFORME_PAGOS_SECRET_FIELDS,
    "auditoria_email_gmail_tokens": GMAIL_TOKEN_SECRET_FIELDS,
}


def is_encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_field(value: Any) -> Any:
    if not isinstance(value, str) or not value or is_encrypted(value):
        return value
    return PREFIX + encrypt_value(value).decode("ascii")


def decrypt_field(value: Any) -> Any:
    if not is_encrypted(value):
        return value
    try:
        return decrypt_value(value[len(PREFIX):].encode("ascii"))
    except ValueError:
        logger.error("No se pudo descifrar un campo de configuración; revise ENCRYPTION_KEY/SECRET_KEY.")
        # Se conserva el valor cifrado para no perderlo en el siguiente guardado.
        return value


def encrypt_fields(data: dict, fields: Iterable[str]) -> dict:
    out = dict(data)
    for f in fields:
        if f in out:
            out[f] = encrypt_field(out[f])
    return out


def decrypt_fields(data: Any, fields: Iterable[str]) -> Any:
    if not isinstance(data, dict):
        return data
    out = dict(data)
    for f in fields:
        if f in out:
            out[f] = decrypt_field(out[f])
    return out


def dumps_encrypted(data: dict, fields: Iterable[str]) -> str:
    return json.dumps(encrypt_fields(data, fields))


def loads_decrypted(raw: str, fields: Iterable[str]) -> Any:
    return decrypt_fields(json.loads(raw), fields)


def encrypt_existing_config_secrets(db) -> int:
    """Cifra los secretos que aún estén en claro. Devuelve cuántas filas se actualizaron."""
    from app.models.configuracion import Configuracion

    updated = 0
    for clave, fields in CONFIG_SECRET_FIELDS.items():
        row = db.get(Configuracion, clave)
        if not row or not row.valor:
            continue
        try:
            data = json.loads(row.valor)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if any(isinstance(data.get(f), str) and data[f] and not is_encrypted(data[f]) for f in fields):
            row.valor = dumps_encrypted(data, fields)
            updated += 1
    if updated:
        db.commit()
        logger.info("Secretos de configuración cifrados en %d fila(s).", updated)
    return updated
