"""Ultimo envio de cada notificacion: planificados, enviados, fecha y hora."""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models.configuracion import Configuracion

logger = logging.getLogger(__name__)

CLAVE_ULTIMO_ENVIO_POR_CASO = "notificaciones_ultimo_envio_por_caso"
TZ_CARACAS = ZoneInfo("America/Caracas")

TAB_A_TIPO_CASO = {
    "dias_1_retraso": "PAGO_1_DIA_ATRASADO",
    "prejudicial": "PREJUDICIAL",
    "dias_10_retraso": "PAGO_10_DIAS_ATRASADO",
    "d_2_antes_vencimiento": "PAGO_2_DIAS_ANTES_PENDIENTE",
    "estado_cuenta": "ESTADO_CUENTA",
    "recibos": "RECIBOS",
}


def _ahora_caracas() -> datetime:
    return datetime.now(TZ_CARACAS)


def _leer_mapa(db: Session) -> Dict[str, Any]:
    row = db.get(Configuracion, CLAVE_ULTIMO_ENVIO_POR_CASO)
    if not row or not row.valor:
        return {}
    try:
        data = json.loads(row.valor)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def registrar_ultimo_envio_caso(
    db: Session,
    *,
    tipo_caso: str,
    planificados: int,
    enviados: int,
    cuando: Optional[datetime] = None,
) -> None:
    """Guarda el ultimo lote de UN tipo. El llamador hace commit."""
    tipo = (tipo_caso or "").strip()
    if not tipo:
        return
    instante = cuando or _ahora_caracas()
    if instante.tzinfo is None:
        instante = instante.replace(tzinfo=TZ_CARACAS)
    else:
        instante = instante.astimezone(TZ_CARACAS)
    mapa = _leer_mapa(db)
    mapa[tipo] = {
        "planificados": max(0, int(planificados)),
        "enviados": max(0, int(enviados)),
        "fecha": instante.strftime("%Y-%m-%d"),
        "hora": instante.strftime("%H:%M"),
        "fecha_envio": instante.replace(tzinfo=None).isoformat(),
    }
    valor = json.dumps(mapa, ensure_ascii=False)
    row = db.get(Configuracion, CLAVE_ULTIMO_ENVIO_POR_CASO)
    if row:
        row.valor = valor
    else:
        db.add(Configuracion(clave=CLAVE_ULTIMO_ENVIO_POR_CASO, valor=valor))


def ultimo_envio_guardado_de_tab(db: Session, tipo_tab: str) -> Optional[Dict[str, Any]]:
    caso = TAB_A_TIPO_CASO.get((tipo_tab or "").strip())
    if not caso:
        return None
    item = _leer_mapa(db).get(caso)
    if not isinstance(item, dict):
        return None
    fecha = str(item.get("fecha") or "").strip()
    hora = str(item.get("hora") or "").strip()
    if not fecha or not hora:
        return None
    try:
        plan = int(item.get("planificados"))
    except (TypeError, ValueError):
        plan = None
    try:
        env = int(item.get("enviados") or 0)
    except (TypeError, ValueError):
        env = 0
    return {
        "fecha": fecha,
        "hora": hora,
        "planificados": plan,
        "enviados": env,
        "cantidad": env,
        "fecha_envio": item.get("fecha_envio"),
    }


def _entero(valor: Any) -> int:
    try:
        return int(valor or 0)
    except (TypeError, ValueError):
        return 0


def registrar_desde_resultado_envio(
    db: Session, tipo_caso: str, resultado: Dict[str, Any]
) -> None:
    """Persiste cifras del lote que acaba de terminar, separadas por notificacion."""
    if not isinstance(resultado, dict) or resultado.get("omitido"):
        return
    por_caso = resultado.get("por_caso")
    if isinstance(por_caso, dict) and por_caso:
        for caso, cifras in por_caso.items():
            if not isinstance(cifras, dict):
                continue
            plan = _entero(cifras.get("planificados"))
            env = _entero(cifras.get("enviados"))
            if plan <= 0 and env <= 0:
                continue
            registrar_ultimo_envio_caso(
                db,
                tipo_caso=str(caso),
                planificados=plan,
                enviados=env,
            )
        return
    tipo = (tipo_caso or "").strip()
    if not tipo:
        return
    env = _entero(resultado.get("enviados"))
    if resultado.get("total_en_lista") is not None:
        plan = _entero(resultado.get("total_en_lista"))
    elif tipo == "ESTADO_CUENTA":
        plan = (
            env
            + _entero(resultado.get("fallidos"))
            + _entero(resultado.get("sin_email"))
            + _entero(resultado.get("omitidos_bloqueados"))
            + _entero(resultado.get("omitidos_pdf"))
        )
    elif tipo == "RECIBOS":
        plan = _entero(resultado.get("cedulas_distintas"))
    else:
        plan = 0
    if plan <= 0 and env <= 0:
        return
    registrar_ultimo_envio_caso(
        db,
        tipo_caso=tipo,
        planificados=plan,
        enviados=env,
    )


def persistir_kpi_resultado_envio(
    db: Session, tipo_caso: str, resultado: Dict[str, Any]
) -> None:
    """Guarda el KPI de esa notificacion y hace commit. No interrumpe el envio."""
    try:
        registrar_desde_resultado_envio(db, tipo_caso, resultado)
        db.commit()
    except Exception:
        logger.exception("[notif] no se pudo guardar KPI del caso %s", tipo_caso)
        try:
            db.rollback()
        except Exception:
            pass
