# -*- coding: utf-8 -*-
"""Progreso del lote Recibos, persistido para que la UI lo consulte durante el envío."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.models.configuracion import Configuracion

logger = logging.getLogger(__name__)

CLAVE_PROGRESO_RECIBOS = "recibos_envio_progreso"


def persist_progreso_recibos(db: Session, payload: Dict[str, Any]) -> None:
    """Guarda el avance. El llamador hace commit."""
    body = dict(payload)
    body["actualizado_utc"] = datetime.now(timezone.utc).isoformat()
    try:
        valor = json.dumps(body, ensure_ascii=False)
    except (TypeError, ValueError) as e:
        logger.warning("persist_progreso_recibos: payload no serializable: %s", e)
        return
    row = db.get(Configuracion, CLAVE_PROGRESO_RECIBOS)
    if row:
        row.valor = valor
    else:
        db.add(Configuracion(clave=CLAVE_PROGRESO_RECIBOS, valor=valor))


def get_progreso_recibos(db: Session) -> Optional[Dict[str, Any]]:
    """Devuelve el último avance guardado o None."""
    try:
        row = db.get(Configuracion, CLAVE_PROGRESO_RECIBOS)
        if row and row.valor:
            data = json.loads(row.valor)
            if isinstance(data, dict):
                return data
    except Exception as e:
        logger.warning("get_progreso_recibos: %s", e)
    return None


def snapshot_progreso_recibos(
    *,
    token: str,
    estado: str,
    procesados: int = 0,
    total: int = 0,
    enviados: int = 0,
    fallidos: int = 0,
    sin_email: int = 0,
    omitidos: int = 0,
    en_curso: int = 0,
    solo_simular: bool = False,
    fecha_dia: str = "",
) -> Dict[str, Any]:
    return {
        "token": str(token or ""),
        "estado": str(estado or ""),
        "procesados": int(procesados or 0),
        "total": int(total or 0),
        "enviados": int(enviados or 0),
        "fallidos": int(fallidos or 0),
        "sin_email": int(sin_email or 0),
        "omitidos": int(omitidos or 0),
        "en_curso": int(en_curso or 0),
        "solo_simular": bool(solo_simular),
        "fecha_dia": str(fecha_dia or ""),
    }
