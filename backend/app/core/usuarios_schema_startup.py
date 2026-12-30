"""Migración en caliente: copia cifrada de la clave vigente."""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)


def ensure_usuarios_password_cifrado(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(
            text("ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS password_cifrado VARCHAR(512)")
        )
        conn.commit()
    logger.info("[Usuarios schema] Columna password_cifrado verificada.")
