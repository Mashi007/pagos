"""Ultimo lote de correos exitosos por tipo_tab, para el KPI de evidencia."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.envio_notificacion import EnvioNotificacion

# Un lote SMTP sigue mientras el hueco entre correos exitosos no pase este margen.
# Una pausa de cupo o el envio del dia siguiente cortan el lote.
HUECO_LOTE = timedelta(minutes=60)


def partes_fecha_envio_negocio(dt: datetime) -> tuple[str, str]:
    """
    fecha_envio es DateTime naive. La sesion PostgreSQL usa America/Caracas,
    asi que now() queda en hora de negocio.
    """
    local = dt
    if local.tzinfo is not None:
        from zoneinfo import ZoneInfo

        local = local.astimezone(ZoneInfo("America/Caracas")).replace(tzinfo=None)
    return local.strftime("%Y-%m-%d"), local.strftime("%H:%M")


def ultimo_envio_desde_fechas(fechas_desc: list[datetime]) -> Optional[Dict[str, Any]]:
    """
    fechas_desc: envios exitosos del mas reciente al mas antiguo.
    Devuelve fecha, hora (Caracas) y cuantos correos forman el ultimo lote.
    """
    limpias = [f for f in fechas_desc if isinstance(f, datetime)]
    if not limpias:
        return None
    ultimo = limpias[0]
    cantidad = 1
    prev = ultimo
    for fecha in limpias[1:]:
        if prev - fecha > HUECO_LOTE:
            break
        prev = fecha
        cantidad += 1
    dia, hora = partes_fecha_envio_negocio(ultimo)
    return {
        "fecha": dia,
        "hora": hora,
        "cantidad": cantidad,
        "fecha_envio": ultimo.isoformat(),
    }


def ultimo_envio_exitoso_kpi(db: Session, tipo_tab: str) -> Optional[Dict[str, Any]]:
    """Cuenta el ultimo lote exitoso de un tipo_tab y toma su fecha/hora."""
    tipo = (tipo_tab or "").strip()
    if not tipo:
        return None
    stmt = (
        select(EnvioNotificacion.fecha_envio)
        .where(
            EnvioNotificacion.tipo_tab == tipo,
            EnvioNotificacion.exito.is_(True),
            EnvioNotificacion.fecha_envio.isnot(None),
        )
        .order_by(EnvioNotificacion.fecha_envio.desc(), EnvioNotificacion.id.desc())
    )
    ultimo: Optional[datetime] = None
    prev: Optional[datetime] = None
    cantidad = 0
    for fecha in db.scalars(stmt):
        if not isinstance(fecha, datetime):
            continue
        if ultimo is None:
            ultimo = fecha
            prev = fecha
            cantidad = 1
            continue
        if prev is not None and prev - fecha > HUECO_LOTE:
            break
        prev = fecha
        cantidad += 1
    if ultimo is None:
        return None
    dia, hora = partes_fecha_envio_negocio(ultimo)
    return {
        "fecha": dia,
        "hora": hora,
        "cantidad": cantidad,
        "fecha_envio": ultimo.isoformat(),
    }
