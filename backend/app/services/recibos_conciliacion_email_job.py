"""
Recibos: correo con PDF de estado de cuenta tras pagos conciliados (tabla pagos).

Criterio de negocio (alineado a BD real):
- Conciliación y marca de pago están en ``pagos`` (``conciliado``, ``fecha_registro``, ``estado``).
- Vínculo con cuotas: ``cuotas.pago_id = pagos.id`` o fila en ``cuota_pagos`` (pagos aplicados a cuotas).
- Ventana por **fecha_registro** (recepción/registro en sistema) en America/Caracas (naive = reloj Caracas).

Ventana (por día de referencia ``fecha_dia`` en America/Caracas): pagos **registrados o conciliados**
ese día calendario 00:00–23:59, más ediciones manuales encoladas. El lote de hoy también arrastra
los pendientes del día anterior. No distingue origen manual o automático.

Regla: el **envío real** (no simulación) solo corre si ``fecha_dia`` es **hoy** ``hoy_negocio()``,
salvo reenvío admin con ``permite_envio_real_fecha_no_hoy``.

Idempotencia en BD: un pago está cubierto si el último recibo enviado a su cédula es posterior a su
ingreso. Si entra otro pago de la misma cédula el mismo día, se reenvía el PDF actualizado y se
registra un slot ``re_*``. Ediciones manuales se encolan con slot ``p_<pago_id>``.

Envío automático por **lotes**: lun-dom en ``RECIBOS_CRON_SLOTS`` (defecto 05:00, 10:00, 11:50,
15:00, 17:00, 18:00, 19:00, 20:00, 21:00, 22:00 Caracas) si ``ENABLE_RECIBOS_CONCILIACION_EMAIL_JOBS``. Opcional ``ENABLE_RECIBOS_ENVIO_INMEDIATO_CARTERA``
(disabled por defecto) dispara al alta en cartera; si está off, solo cron + manual admin.

PDF: misma fuente que el portal (``obtener_datos_estado_cuenta_cliente`` + ``generar_pdf_estado_cuenta``),
con ``base_url`` y ``recibo_token`` resueltos por ``base_url_y_token_recibo_para_pdf_estado_cuenta`` (sin
``Request``: URL pública vía ``get_effective_api_public_base_url()``). Si no hay base resolvible, el PDF va
sin enlaces «Ver recibo».
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.email import send_email
from app.core.email_config_holder import get_email_activo_servicio, get_modo_pruebas_email
from app.models.pago import Pago
from app.models.envio_notificacion import EnvioNotificacion
from app.models.recibos_email_envio import RecibosEmailEnvio
from app.services.cuota_estado import TZ_NEGOCIO, hoy_negocio
from app.services.documentos_cliente_centro import (
    base_url_y_token_recibo_para_pdf_estado_cuenta,
    generar_pdf_estado_cuenta,
    obtener_datos_estado_cuenta_cliente,
    obtener_recibos_cliente_estado_cuenta,
)
from app.services.notificaciones_exclusion_desistimiento import (
    cliente_bloqueado_para_notificacion,
)
from app.utils.cedula_almacenamiento import texto_cedula_comparable_bd

logger = logging.getLogger(__name__)

# Slot actual en recibos_email_envio (ventana día calendario 00:00–23:45 Caracas).
RECIBOS_VENTANA_SLOT = "dia_00_2345"
# Ventana histórica (24 h hasta 15:00). Se sigue considerando al decidir «ya enviado» para no duplicar.
RECIBOS_VENTANA_SLOT_LEGACY = "hasta_15_24h"
RECIBOS_VENTANA_SLOTS_IDEMPOTENCIA = (RECIBOS_VENTANA_SLOT, RECIBOS_VENTANA_SLOT_LEGACY)

# PDF adjunto: enlaces «Ver recibo» (GET …/estado-cuenta/public/recibo-pago) requieren URL absoluta + JWT.
# La base pública se resuelve con ``get_effective_api_public_base_url()`` (BACKEND_PUBLIC_URL u orígenes de
# FRONTEND_PUBLIC_URL / GOOGLE_REDIRECT_URI en el mismo host).


def _base_url_publico_recibos_pdf() -> str:
    from app.core.config import get_effective_api_public_base_url

    return get_effective_api_public_base_url()


def _recibo_token_para_pdf_recibos(cedula_lookup_norm: str) -> Optional[str]:
    """Mismo tipo `recibo` que `create_recibo_token` en estado de cuenta público; sub = cédula comparable."""
    from app.core.security import create_recibo_token

    ced = (cedula_lookup_norm or "").strip()
    if not ced:
        return None
    return create_recibo_token(ced, expire_hours=168)


def ruta_archivo_plantilla_recibos_confirmacion() -> Path:
    """Ruta absoluta de ``recibos_confirmacion_pago_email.html`` (mismo directorio que este módulo)."""
    return Path(__file__).resolve().with_name("recibos_confirmacion_pago_email.html")


# Clave en ``configuracion.valor`` (Text): HTML crudo guardado desde admin. Prioridad sobre archivo en disco
# para que job y API en varias réplicas usen la misma plantilla (p. ej. cloud sin FS compartido).
RECIBOS_PLANTILLA_HTML_CLAVE = "recibos_plantilla_correo_html"


def persistir_plantilla_recibos_html_en_bd(db: Session, html: str) -> None:
    """Inserta o actualiza la plantilla Recibos en la tabla ``configuracion``."""
    from app.models.configuracion import Configuracion

    row = db.get(Configuracion, RECIBOS_PLANTILLA_HTML_CLAVE)
    if row:
        row.valor = html
    else:
        db.add(Configuracion(clave=RECIBOS_PLANTILLA_HTML_CLAVE, valor=html))


def _cuerpo_html_recibos_confirmacion(db: Optional[Session] = None) -> str:
    """HTML del correo Recibos (confirmación + adjunto).

    Orden: si ``db`` está disponible y existe fila ``recibos_plantilla_correo_html`` no vacía en
    ``configuracion``, se usa (misma copia en todos los workers). Si no, se lee el archivo en disco
    empaquetado con el código (fallback / desarrollo local).
    """
    if db is not None:
        try:
            from app.models.configuracion import Configuracion

            row = db.get(Configuracion, RECIBOS_PLANTILLA_HTML_CLAVE)
            if isinstance(row, Configuracion):
                v = (row.valor or "").strip()
                if v:
                    return v
        except Exception:
            logger.exception("recibos: error leyendo plantilla HTML desde configuracion; se usa archivo")
    return ruta_archivo_plantilla_recibos_confirmacion().read_text(encoding="utf-8")


def bounds_fecha_registro_recibos_dia_caracas_00_2345(fecha_dia: date) -> Tuple[datetime, datetime]:
    """
    Día calendario Caracas completo (naive) para ``pagos.fecha_registro``.

    Antes el tope era 23:45; eso omitía altas de revisión manual / lote tarde
    (23:45–23:59) y al día siguiente ya no caían en la ventana. El slot de
    idempotencia sigue llamándose ``dia_00_2345``.
    """
    tz = ZoneInfo(TZ_NEGOCIO)
    start = datetime.combine(fecha_dia, time(0, 0, 0), tzinfo=tz).replace(tzinfo=None)
    end = datetime.combine(fecha_dia, time(23, 59, 59), tzinfo=tz).replace(tzinfo=None)
    return start, end


# Reenvío del mismo día cuando entra otro pago de la misma cédula (slot String(16)).
RECIBOS_SLOT_REENVIO_PREFIX = "re_"
# Pago editado/aprobado manualmente que debe entrar en el próximo lote.
RECIBOS_SLOT_PENDIENTE_PREFIX = "p_"


def _naive_caracas(ts: Optional[datetime]) -> Optional[datetime]:
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts
    return ts.astimezone(ZoneInfo(TZ_NEGOCIO)).replace(tzinfo=None)


def _ahora_caracas() -> datetime:
    return datetime.now(ZoneInfo(TZ_NEGOCIO))


def fecha_evento_recibos_pago(pg: Any) -> Optional[datetime]:
    """Momento en que el pago quedó listo para Recibos: registro o conciliación posterior."""
    reg = _naive_caracas(getattr(pg, "fecha_registro", None))
    conc = _naive_caracas(getattr(pg, "fecha_conciliacion", None))
    if conc is None:
        return reg
    if reg is None:
        return conc
    delta = conc - reg
    # Histórico de Cobros guardado en UTC: ~4 h por delante del registro Caracas.
    if timedelta(hours=3, minutes=58) <= delta <= timedelta(hours=4, minutes=2):
        return reg
    return max(reg, conc)


def _inicio_ventana_recibos(fecha_dia: date) -> date:
    """El lote de hoy arrastra pendientes del día anterior (altas tras el último horario)."""
    if fecha_dia == hoy_negocio():
        return fecha_dia - timedelta(days=1)
    return fecha_dia


def _filas_envio_recibos(db: Session, desde: date) -> List[Any]:
    return list(
        db.execute(
            select(
                RecibosEmailEnvio.cedula_normalizada,
                RecibosEmailEnvio.fecha_dia,
                RecibosEmailEnvio.slot,
                RecibosEmailEnvio.creado_en,
            ).where(RecibosEmailEnvio.fecha_dia >= desde)
        ).all()
    )


def _cobertura_recibos(filas: List[Any]) -> Dict[str, datetime]:
    """Último envío exitoso por cédula (hora Caracas naive)."""
    out: Dict[str, datetime] = {}
    for ced, _dia, slot, creado in filas:
        slot = str(slot or "")
        if slot not in RECIBOS_VENTANA_SLOTS_IDEMPOTENCIA and not slot.startswith(
            RECIBOS_SLOT_REENVIO_PREFIX
        ):
            continue
        ts = _naive_caracas(creado)
        k = str(ced or "").strip()
        if k and ts is not None and (k not in out or ts > out[k]):
            out[k] = ts
    return out


def _pendientes_manuales_recibos(filas: List[Any], desde: date, hasta: date) -> Dict[int, datetime]:
    out: Dict[int, datetime] = {}
    for _ced, dia, slot, creado in filas:
        slot = str(slot or "")
        if not slot.startswith(RECIBOS_SLOT_PENDIENTE_PREFIX) or not (desde <= dia <= hasta):
            continue
        try:
            pid = int(slot[len(RECIBOS_SLOT_PENDIENTE_PREFIX):])
        except ValueError:
            continue
        ts = _naive_caracas(creado)
        if ts is not None and (pid not in out or ts > out[pid]):
            out[pid] = ts
    return out


def pagos_recibos_ventana_orm(
    db: Session,
    *,
    fecha_dia: date,
    solo_pendientes: bool = False,
) -> List[Tuple[Pago, datetime, bool]]:
    """
    Pagos de cartera para Recibos, sin importar si entraron manual o automáticamente.

    Devuelve ``(pago, evento, reenvio)``. Un pago está pendiente si su registro,
    conciliación o edición manual es posterior al último recibo enviado a esa cédula.
    ``reenvio`` indica que la cédula ya recibió un recibo en ``fecha_dia``.
    """
    desde = _inicio_ventana_recibos(fecha_dia)
    start_naive, _ = bounds_fecha_registro_recibos_dia_caracas_00_2345(desde)
    _, end_naive = bounds_fecha_registro_recibos_dia_caracas_00_2345(fecha_dia)
    end_excl = end_naive + timedelta(seconds=1)

    filas = _filas_envio_recibos(db, desde)
    cobertura = _cobertura_recibos(filas)
    manuales = _pendientes_manuales_recibos(filas, desde, fecha_dia)
    enviados_dia = {
        str(ced or "").strip()
        for ced, dia, slot, _c in filas
        if dia == fecha_dia and slot in RECIBOS_VENTANA_SLOTS_IDEMPOTENCIA
    }

    ventana = [
        and_(Pago.fecha_registro >= start_naive, Pago.fecha_registro < end_excl),
        and_(Pago.fecha_conciliacion >= start_naive, Pago.fecha_conciliacion < end_excl),
    ]
    if manuales:
        ventana.append(Pago.id.in_(sorted(manuales)))
    rows = db.execute(
        select(Pago)
        .where(
            _where_pago_estado_elegible_recibos(),
            or_(*ventana),
            Pago.cedula_cliente.isnot(None),
            func.length(func.trim(Pago.cedula_cliente)) > 0,
        )
        .order_by(Pago.fecha_registro.asc(), Pago.id.asc())
    ).scalars().all()

    out: List[Tuple[Pago, datetime, bool]] = []
    for pg in rows:
        evento = fecha_evento_recibos_pago(pg) or start_naive
        manual = manuales.get(int(pg.id))
        if manual is not None:
            evento = max(evento, manual)
        elif evento < start_naive or (evento >= end_excl and fecha_dia != hoy_negocio()):
            continue
        ced = texto_cedula_comparable_bd((getattr(pg, "cedula_cliente", None) or "").strip())
        ultimo = cobertura.get(ced)
        pendiente = ultimo is None or evento > ultimo
        if not pendiente:
            # Pendientes de ayer ya enviados no forman parte del lote de hoy.
            if solo_pendientes or evento.date() < fecha_dia:
                continue
        out.append((pg, evento, pendiente and ced in enviados_dia))
    return out


def listar_pagos_recibos_ventana(
    db: Session,
    *,
    fecha_dia: date,
    excluir_cedulas_ya_enviadas: bool = False,
) -> List[Dict[str, Any]]:
    """Pagos registrados o conciliados en el día Caracas (no exige cuota aplicada).

    Si ``excluir_cedulas_ya_enviadas`` es True, omite los pagos ya cubiertos por un
    recibo enviado después de su ingreso (listado y envío real solo pendientes).
    La simulación (``solo_simular``) usa False para seguir viendo toda la ventana.
    """
    out: List[Dict[str, Any]] = []
    for pg, evento, reenvio in pagos_recibos_ventana_orm(
        db, fecha_dia=fecha_dia, solo_pendientes=excluir_cedulas_ya_enviadas
    ):
        ced = (getattr(pg, "cedula_cliente", None) or "").strip()
        pid = getattr(pg, "prestamo_id", None)
        out.append(
            {
                "pago_id": int(pg.id),
                "prestamo_id": int(pid) if pid is not None else None,
                "cedula": ced,
                "cedula_normalizada": texto_cedula_comparable_bd(ced),
                "fecha_registro": pg.fecha_registro.isoformat() if pg.fecha_registro else None,
                "fecha_evento": evento.isoformat(),
                "reenvio": reenvio,
                "monto_pagado": float(getattr(pg, "monto_pagado", 0) or 0),
                "usuario_registro": (getattr(pg, "usuario_registro", None) or None),
            }
        )
    return out


def _registrar_envio_recibos(
    db: Session,
    *,
    cedula_norm: str,
    fecha_dia: date,
    pagos: List[Dict[str, Any]],
    corte: datetime,
) -> None:
    """Marca la cobertura del recibo enviado a la cédula."""
    ts = corte
    for p in pagos:
        if (p.get("cedula_normalizada") or "").strip() != cedula_norm:
            continue
        raw = p.get("fecha_evento")
        if raw:
            ev = datetime.fromisoformat(raw).replace(tzinfo=ZoneInfo(TZ_NEGOCIO))
            ts = max(ts, ev)
    if not _ya_enviado_recibo(db, cedula_norm, fecha_dia):
        slot = RECIBOS_VENTANA_SLOT
    else:
        slot = f"{RECIBOS_SLOT_REENVIO_PREFIX}{ts.strftime('%H%M%S%f')}"[:16]
    db.add(
        RecibosEmailEnvio(
            cedula_normalizada=cedula_norm,
            fecha_dia=fecha_dia,
            slot=slot,
            creado_en=ts,
        )
    )


def encolar_recibos_para_proximo_lote(db: Session, pago_ids: List[int]) -> int:
    """Deja pagos editados o aprobados a mano pendientes para el próximo lote de Recibos."""
    if not pago_ids:
        return 0
    ahora = _ahora_caracas()
    dia = hoy_negocio()
    n = 0
    for pg in db.execute(select(Pago).where(Pago.id.in_(pago_ids))).scalars().all():
        if not _pago_elegible_recibos_estado(pg):
            continue
        ced = texto_cedula_comparable_bd((getattr(pg, "cedula_cliente", None) or "").strip())
        if not ced:
            continue
        slot = f"{RECIBOS_SLOT_PENDIENTE_PREFIX}{int(pg.id)}"[:16]
        row = db.execute(
            select(RecibosEmailEnvio).where(
                RecibosEmailEnvio.cedula_normalizada == ced,
                RecibosEmailEnvio.fecha_dia == dia,
                RecibosEmailEnvio.slot == slot,
            )
        ).scalar_one_or_none()
        if row is None:
            db.add(
                RecibosEmailEnvio(
                    cedula_normalizada=ced, fecha_dia=dia, slot=slot, creado_en=ahora
                )
            )
        else:
            row.creado_en = ahora
        n += 1
    if n:
        db.commit()
    return n


def filtrar_pagos_recibos_alineados_listado(
    db: Session, pagos: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Misma exclusión que el listado Recibos: préstamo LIQUIDADO/DESISTIMIENTO o titular bloqueado.

    No elimina filas sintéticas (pago_id vacío) usadas para reenvío RM fuera de ventana.
    """
    if not pagos:
        return pagos
    from app.constants.prestamo_estados import ESTADOS_PRESTAMO_EXCLUIDOS_COBRANZA_NOTIF
    from app.models.prestamo import Prestamo
    from app.services.notificaciones_exclusion_desistimiento import (
        cliente_bloqueado_para_notificacion,
        cliente_ids_bloqueados_para_notificacion,
    )

    sintet = [p for p in pagos if p.get("pago_id") in (None, 0)]
    reales = [p for p in pagos if p.get("pago_id") not in (None, 0)]
    if not reales:
        return pagos

    pids: set[int] = set()
    for p in reales:
        raw = p.get("prestamo_id")
        if raw is None:
            continue
        try:
            pids.add(int(raw))
        except (TypeError, ValueError):
            continue

    prestamo_por_id: Dict[int, Any] = {}
    if pids:
        fetched = db.scalars(select(Prestamo).where(Prestamo.id.in_(sorted(pids)))).all()
        if not isinstance(fetched, (list, tuple)):
            return pagos
        for pr in fetched:
            prestamo_por_id[int(pr.id)] = pr

    _estados_bloqueo = {str(e).strip().upper() for e in ESTADOS_PRESTAMO_EXCLUIDOS_COBRANZA_NOTIF}
    prestamos_bloqueados = {
        pid
        for pid, pr in prestamo_por_id.items()
        if str(getattr(pr, "estado", None) or "").strip().upper() in _estados_bloqueo
    }
    cliente_ids = {
        int(pr.cliente_id)
        for pr in prestamo_por_id.values()
        if getattr(pr, "cliente_id", None) is not None
    }
    clientes_bloqueados = cliente_ids_bloqueados_para_notificacion(db, cliente_ids)

    out: List[Dict[str, Any]] = []
    ced_bloq_cache: Dict[str, bool] = {}
    for p in reales:
        raw_pid = p.get("prestamo_id")
        pid: Optional[int] = None
        if raw_pid is not None:
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                pid = None
        if pid is not None and pid in prestamos_bloqueados:
            continue
        pr = prestamo_por_id.get(pid) if pid is not None else None
        cid = int(pr.cliente_id) if pr is not None and pr.cliente_id is not None else None
        if cid is not None and cid in clientes_bloqueados:
            continue
        if cid is None:
            ced_k = (p.get("cedula_normalizada") or p.get("cedula") or "").strip()
            if ced_k:
                if ced_k not in ced_bloq_cache:
                    try:
                        bloq, _m = cliente_bloqueado_para_notificacion(db, cedula=ced_k)
                        ced_bloq_cache[ced_k] = bool(bloq)
                    except (TypeError, ValueError):
                        ced_bloq_cache[ced_k] = False
                if ced_bloq_cache[ced_k]:
                    continue
        out.append(p)
    return out + sintet


def _cedulas_distintas_desde_pagos(rows: List[Dict[str, Any]]) -> List[str]:
    """Una clave de envío por cédula: N pagos del mismo préstamo (o de varios) → 1 correo."""
    seen: set[str] = set()
    ordered: List[str] = []
    for r in rows:
        k = (r.get("cedula_normalizada") or "").strip()
        if not k or k in seen:
            continue
        seen.add(k)
        ordered.append(k)
    return ordered


def _resumen_pagos_de_cedula(rows: List[Dict[str, Any]], cedula_norm: str) -> Dict[str, Any]:
    """Pagos de la ventana colapsados en un solo destino de envío (misma cédula)."""
    mine = [r for r in rows if (r.get("cedula_normalizada") or "").strip() == cedula_norm]
    prestamos: List[int] = []
    seen_p: set[int] = set()
    for r in mine:
        raw = r.get("prestamo_id")
        if raw is None:
            continue
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        if pid in seen_p:
            continue
        seen_p.add(pid)
        prestamos.append(pid)
    return {
        "pagos_en_ventana": len(mine),
        "pagos_ids": [int(r["pago_id"]) for r in mine if r.get("pago_id") is not None],
        "prestamo_ids": prestamos,
    }


def _ya_enviado_recibo(db: Session, cedula_norm: str, fecha_dia: date) -> bool:
    row = db.execute(
        select(RecibosEmailEnvio.id).where(
            RecibosEmailEnvio.cedula_normalizada == cedula_norm,
            RecibosEmailEnvio.fecha_dia == fecha_dia,
            RecibosEmailEnvio.slot.in_(RECIBOS_VENTANA_SLOTS_IDEMPOTENCIA),
        ).limit(1)
    ).scalar_one_or_none()
    return row is not None


def usuario_puede_disparar_recibos_revision_manual(user: Any) -> bool:
    """Operador, administrador o gerente/supervisor (misma mutación que revisión manual)."""
    from app.core.rol_normalization import canonical_rol

    if user is None:
        return False
    if isinstance(user, dict):
        rol = user.get("rol")
    else:
        rol = getattr(user, "rol", None)
    return canonical_rol(rol) in ("admin", "operator", "manager")


def _pago_elegible_recibos_estado(pago: Any) -> bool:
    """True si el pago en cartera puede disparar Recibos (estado de cuenta)."""
    est = str(getattr(pago, "estado", "") or "").strip().upper()
    if est in ("ANULADO_IMPORT", "DUPLICADO", "CANCELADO", "RECHAZADO", "REVERSADO"):
        return False
    if "ANUL" in est or "REVERS" in est:
        return False
    if bool(getattr(pago, "conciliado", False)):
        return True
    return est in ("PAGADO", "PAGO_ADELANTADO", "ADELANTADO")


def _where_pago_estado_elegible_recibos():
    """Filtro SQL: PAGADO / adelantado o conciliado (misma regla que ``_pago_elegible_recibos_estado``)."""
    est = func.upper(func.trim(func.coalesce(Pago.estado, "")))
    return or_(
        est.in_(("PAGADO", "PAGO_ADELANTADO", "ADELANTADO")),
        and_(
            Pago.conciliado.is_(True),
            est.notin_(("DUPLICADO", "CANCELADO", "RECHAZADO")),
            est.notlike("%ANUL%"),
            est.notlike("%REVERS%"),
        ),
    )


def intentar_envio_recibos_tras_pago_en_cartera(
    db: Session,
    *,
    pago: Any,
    user: Any = None,
    origen_revision_manual: bool = False,
    reenviar_si_ya_enviado: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """
    Dispara Recibos (1 correo por cédula + PDF estado de cuenta) tras un pago en cartera.

    Cobertura: OCR/Infopagos, aprobar reportados, create/edit API, revisión manual, etc.
    No inventa datos: solo corre si el pago está conciliado/pagado y hay email activo Recibos.

    - ``origen_revision_manual``: exige rol staff y por defecto reenvía SMTP si ya hubo envío hoy.
    - Vías automáticas: no exigen rol; por defecto no reenvían (idempotencia por cédula/día).
    Nunca propaga excepción (no debe tumbar el alta del pago).
    """
    if not recibos_envio_inmediato_cartera_habilitado():
        logger.debug(
            "recibos cartera: intento omitido (envío inmediato off); esperar RECIBOS_CRON_SLOTS."
        )
        return None
    if origen_revision_manual and not usuario_puede_disparar_recibos_revision_manual(user):
        return None
    if not _pago_elegible_recibos_estado(pago):
        return None
    ced_raw = (getattr(pago, "cedula_cliente", None) or "").strip()
    ced = texto_cedula_comparable_bd(ced_raw)
    if not ced:
        return None
    if not get_email_activo_servicio("recibos"):
        logger.info(
            "recibos cartera: email_activo_recibos desactivado; no se envía cedula=%s pago_id=%s",
            ced,
            getattr(pago, "id", None),
        )
        return None
    # Producto: cada alta/edición en cartera debe intentar Recibos (PDF al día), salvo
    # LIQUIDADO/DESISTIMIENTO; reenviar el mismo día si ya hubo correo.
    reenviar = True if reenviar_si_ya_enviado is None else bool(reenviar_si_ya_enviado)
    try:
        return ejecutar_recibos_envio_slot(
            db,
            fecha_dia=hoy_negocio(),
            solo_simular=False,
            solo_cedulas=[ced],
            reenviar_si_ya_enviado=reenviar,
            permitir_envio_si_sin_filas_ventana=True,
        )
    except Exception:
        logger.exception(
            "recibos cartera: fallo envío tras alta pago id=%s cedula=%s origen_rm=%s",
            getattr(pago, "id", None),
            ced,
            origen_revision_manual,
        )
        return None


def snapshot_campos_recibos_edicion(pago: Any) -> Dict[str, Any]:
    """Monto, fecha, préstamo, estado y cédula usados para decidir reenvío."""
    fp = getattr(pago, "fecha_pago", None)
    if hasattr(fp, "date") and callable(getattr(fp, "date", None)):
        try:
            fp = fp.date()
        except Exception:
            pass
    ced_raw = getattr(pago, "cedula_cliente", None) or ""
    prestamo_id = getattr(pago, "prestamo_id", None)
    try:
        prestamo_n = int(prestamo_id) if prestamo_id is not None else None
    except (TypeError, ValueError):
        prestamo_n = None
    try:
        monto = float(getattr(pago, "monto_pagado", None) or 0)
    except (TypeError, ValueError):
        monto = 0.0
    return {
        "monto_pagado": round(monto, 2),
        "fecha_pago": fp,
        "prestamo_id": prestamo_n,
        "estado": str(getattr(pago, "estado", "") or "").strip().upper(),
        "cedula": texto_cedula_comparable_bd(ced_raw) or "",
        "conciliado": bool(getattr(pago, "conciliado", False)),
    }


def edicion_requiere_reenvio_recibos(antes: Optional[Dict[str, Any]], pago: Any) -> bool:
    """True si la edición cambió monto, fecha, préstamo, estado o cédula."""
    if not antes:
        return False
    ahora = snapshot_campos_recibos_edicion(pago)
    if abs(float(antes.get("monto_pagado") or 0) - float(ahora["monto_pagado"] or 0)) >= 0.01:
        return True
    if antes.get("fecha_pago") != ahora.get("fecha_pago"):
        return True
    if antes.get("prestamo_id") != ahora.get("prestamo_id"):
        return True
    if (antes.get("estado") or "") != (ahora.get("estado") or ""):
        return True
    if (antes.get("cedula") or "") != (ahora.get("cedula") or ""):
        return True
    if "conciliado" in antes and bool(antes["conciliado"]) != ahora["conciliado"]:
        return True
    return False


def recibos_envio_inmediato_cartera_habilitado() -> bool:
    """True si está permitido SMTP Recibos al guardar pago (no solo lotes cron)."""
    from app.core.config import settings

    return bool(getattr(settings, "ENABLE_RECIBOS_ENVIO_INMEDIATO_CARTERA", False))


def programar_recibos_tras_cascada_aplicada(
    pago_id: Optional[int],
    *,
    usuario_id: Optional[int] = None,
) -> None:
    """
    Tras cascada BG/sync (pagos ya aplicados a cuotas): reintenta Recibos.
    Reenvía SMTP si ya hubo correo hoy (PDF alineado con amortización).
    """
    if pago_id is None:
        return
    try:
        pid = int(pago_id)
    except (TypeError, ValueError):
        return
    if pid <= 0:
        return
    programar_intentar_envio_recibos_tras_pagos_en_cartera(
        [pid],
        reenviar_si_ya_enviado=True,
        usuario_id=usuario_id,
    )


def programar_intentar_envio_recibos_tras_pagos_en_cartera(
    pago_ids: Any,
    *,
    origen_revision_manual: bool = False,
    reenviar_si_ya_enviado: Optional[bool] = None,
    usuario_id: Optional[int] = None,
) -> None:
    """Post-commit: hilo daemon llama ``intentar_envio_recibos_tras_pago_en_cartera`` por cada id."""
    inmediato = recibos_envio_inmediato_cartera_habilitado()
    if not inmediato and not (reenviar_si_ya_enviado or origen_revision_manual):
        logger.debug(
            "recibos cartera: envío inmediato desactivado (ENABLE_RECIBOS_ENVIO_INMEDIATO_CARTERA=false); "
            "usar lotes RECIBOS_CRON_SLOTS o manual."
        )
        return
    ids: List[int] = []
    seen: set[int] = set()
    for raw in pago_ids or []:
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid in seen:
            continue
        seen.add(pid)
        ids.append(pid)
    if not ids:
        return

    if not inmediato:
        from app.core.database import SessionLocal

        db_cola = SessionLocal()
        try:
            encolar_recibos_para_proximo_lote(db_cola, ids)
        except Exception:
            db_cola.rollback()
            logger.exception("recibos: no se pudo encolar pago_ids=%s", ids[:30])
        finally:
            db_cola.close()
        return

    def _run() -> None:
        from app.core.database import SessionLocal
        from app.models.user import User

        db = SessionLocal()
        try:
            user = None
            if usuario_id is not None:
                try:
                    user = db.get(User, int(usuario_id))
                except Exception:
                    user = None
            for pid in ids:
                pago = db.get(Pago, pid)
                if pago is None:
                    continue
                intentar_envio_recibos_tras_pago_en_cartera(
                    db,
                    pago=pago,
                    user=user,
                    origen_revision_manual=origen_revision_manual,
                    reenviar_si_ya_enviado=reenviar_si_ya_enviado,
                )
        except Exception:
            logger.exception(
                "recibos async: fallo lote pago_ids=%s origen_rm=%s",
                ids[:30],
                origen_revision_manual,
            )
        finally:
            try:
                db.close()
            except Exception:
                pass

    threading.Thread(
        target=_run,
        name=f"recibos-cartera-{ids[0]}",
        daemon=True,
    ).start()


def intentar_envio_recibos_tras_pago_revision_manual(
    db: Session,
    *,
    pago: Any,
    user: Any = None,
    origen_revision_manual: bool = False,
) -> Optional[Dict[str, Any]]:
    """Tras guardar en RM (staff): un Recibos por cédula (reenvío permitido el mismo día)."""
    if not origen_revision_manual:
        return None
    return intentar_envio_recibos_tras_pago_en_cartera(
        db,
        pago=pago,
        user=user,
        origen_revision_manual=True,
        reenviar_si_ya_enviado=True,
    )


def ejecutar_recibos_envio_slot(
    db: Session,
    *,
    fecha_dia: date,
    solo_simular: bool = False,
    permite_envio_real_fecha_no_hoy: bool = False,
    solo_cedulas: Optional[List[str]] = None,
    reenviar_si_ya_enviado: bool = False,
    permitir_envio_si_sin_filas_ventana: bool = False,
    max_cedulas: Optional[int] = None,
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    Por cada cédula distinta con pagos en ventana (N pagos del mismo préstamo = 1 correo):
    genera estado de cuenta y envía a correos del cliente.
    Si ``solo_simular`` es True: no persiste ``recibos_email_envio`` ni idempotencia de envío real;
    sí genera el **mismo PDF** de estado de cuenta que el envío real. Si además está activo
    **modo pruebas Recibos** (config Email) con correos de prueba, envía **una muestra por SMTP**
    (mismo adjunto y HTML) redirigido a esos correos. Si modo pruebas está apagado, solo devuelve
    detalle con tamaño del PDF y destinatarios del cliente (sin SMTP).

    Envío real: por defecto ``fecha_dia`` debe ser ``hoy_negocio()`` (jobs programados). El endpoint
    admin puede pasar ``permite_envio_real_fecha_no_hoy=True`` para reenviar un lote de recepción de
    un día anterior (misma ventana ``fecha_registro`` 00:00–23:45 Caracas de ese día).

    ``solo_cedulas``: limita el lote (p. ej. un pago guardado en revisión manual).
    ``reenviar_si_ya_enviado``: SMTP de nuevo (PDF actualizado); no inserta otra fila
    en ``recibos_email_envio`` si ya existe.
    ``permitir_envio_si_sin_filas_ventana``: si la cédula no cae en 00:00–23:45, igual
    envía el estado de cuenta vigente (altas RM después de las 23:45).
    """
    hoy = hoy_negocio()
    if (
        not solo_simular
        and fecha_dia != hoy
        and not permite_envio_real_fecha_no_hoy
    ):
        logger.info(
            "recibos: envío real rechazado — fecha_dia=%s ≠ hoy Caracas %s (solo recepción del día del job).",
            fecha_dia.isoformat(),
            hoy.isoformat(),
        )
        return {
            "fecha_dia": fecha_dia.isoformat(),
            "hoy_negocio": hoy.isoformat(),
            "slot": RECIBOS_VENTANA_SLOT,
            "solo_simular": solo_simular,
            "sin_casos_en_ventana": False,
            "error": "envio_real_solo_fecha_recepcion_hoy_caracas",
            "pagos_en_ventana": 0,
            "cedulas_distintas": 0,
            "enviados": 0,
            "fallidos": 0,
            "omitidos_sin_email": 0,
            "omitidos_ya_enviado": 0,
            "omitidos_desistimiento": 0,
            "omitidos_sin_datos": 0,
            "omitidos_error_estado_cuenta": 0,
            "omitidos_cedula_desalineada": 0,
            "detalles": [],
        }

    corte_envio = _ahora_caracas()
    pagos = listar_pagos_recibos_ventana(
        db,
        fecha_dia=fecha_dia,
        excluir_cedulas_ya_enviadas=(
            (not solo_simular) and (not reenviar_si_ya_enviado) and (not solo_cedulas)
        ),
    )
    if solo_cedulas:
        allow = {
            texto_cedula_comparable_bd(str(c or "").strip())
            for c in solo_cedulas
            if c and str(c).strip()
        }
        allow.discard("")
        pagos = [p for p in pagos if (p.get("cedula_normalizada") or "").strip() in allow]
        if permitir_envio_si_sin_filas_ventana:
            have = {(p.get("cedula_normalizada") or "").strip() for p in pagos}
            for ced in sorted(allow):
                if ced and ced not in have:
                    pagos.append(
                        {
                            "pago_id": None,
                            "prestamo_id": None,
                            "cedula": ced,
                            "cedula_normalizada": ced,
                            "fecha_registro": None,
                            "monto_pagado": 0.0,
                            "usuario_registro": None,
                        }
                    )
    pagos = filtrar_pagos_recibos_alineados_listado(db, pagos)
    cedulas = _cedulas_distintas_desde_pagos(pagos)
    max_cedulas_lote = (
        int(max_cedulas)
        if max_cedulas is not None and int(max_cedulas) > 0
        else None
    )
    if max_cedulas_lote is not None and len(cedulas) > max_cedulas_lote:
        cedulas = cedulas[:max_cedulas_lote]
        allow_lote = set(cedulas)
        pagos = [
            p
            for p in pagos
            if (p.get("cedula_normalizada") or "").strip() in allow_lote
        ]

    if not pagos or not cedulas:
        logger.info(
            "recibos: sin casos en ventana (no se envía correo a nadie): fecha_dia=%s slot=%s pagos=%s",
            fecha_dia.isoformat(),
            RECIBOS_VENTANA_SLOT,
            len(pagos),
        )
        return {
            "fecha_dia": fecha_dia.isoformat(),
            "slot": RECIBOS_VENTANA_SLOT,
            "solo_simular": solo_simular,
            "sin_casos_en_ventana": True,
            "pagos_en_ventana": len(pagos),
            "cedulas_distintas": len(cedulas),
            "enviados": 0,
            "fallidos": 0,
            "omitidos_sin_email": 0,
            "omitidos_ya_enviado": 0,
            "omitidos_desistimiento": 0,
            "omitidos_sin_datos": 0,
            "omitidos_error_estado_cuenta": 0,
            "omitidos_cedula_desalineada": 0,
            "detalles": [],
        }

    if not solo_simular and not get_email_activo_servicio("recibos"):
        return {
            "fecha_dia": fecha_dia.isoformat(),
            "slot": RECIBOS_VENTANA_SLOT,
            "solo_simular": solo_simular,
            "sin_casos_en_ventana": False,
            "error": "email_activo_recibos_desactivado",
            "pagos_en_ventana": len(pagos),
            "cedulas_distintas": len(cedulas),
            "enviados": 0,
            "fallidos": 0,
            "omitidos_sin_email": 0,
            "omitidos_ya_enviado": 0,
            "omitidos_desistimiento": 0,
            "omitidos_sin_datos": 0,
            "omitidos_error_estado_cuenta": 0,
            "omitidos_cedula_desalineada": 0,
            "detalles": [],
        }
    enviados = 0
    fallidos = 0
    omitidos_sin_email = 0
    omitidos_ya_enviado = 0
    omitidos_desistimiento = 0
    omitidos_sin_datos = 0
    omitidos_error_estado_cuenta = 0
    omitidos_cedula_desalineada = 0
    detalles: List[Dict[str, Any]] = []
    recibos_pdf_sin_base_url_logged = False
    procesados_cedulas = 0
    total_cedulas = len(cedulas)

    def _omitidos_progreso() -> int:
        return (
            omitidos_sin_email
            + omitidos_ya_enviado
            + omitidos_desistimiento
            + omitidos_sin_datos
            + omitidos_error_estado_cuenta
            + omitidos_cedula_desalineada
        )

    def _emit_progreso(*, en_curso: int = 0) -> None:
        if not on_progress:
            return
        try:
            on_progress(
                {
                    "procesados": int(procesados_cedulas),
                    "total": int(total_cedulas),
                    "enviados": int(enviados),
                    "fallidos": int(fallidos),
                    "sin_email": int(omitidos_sin_email),
                    "omitidos": int(_omitidos_progreso()),
                    "en_curso": int(en_curso or 0),
                    "solo_simular": bool(solo_simular),
                    "fecha_dia": fecha_dia.isoformat(),
                }
            )
        except Exception:
            logger.debug("recibos: on_progress fallo", exc_info=True)

    _emit_progreso()

    cedulas_reenvio = {
        (p.get("cedula_normalizada") or "").strip() for p in pagos if p.get("reenvio")
    }
    for indice, cedula_norm in enumerate(cedulas, start=1):
        _emit_progreso(en_curso=indice)
        try:
            if (
                not solo_simular
                and _ya_enviado_recibo(db, cedula_norm, fecha_dia)
                and not reenviar_si_ya_enviado
                and cedula_norm not in cedulas_reenvio
            ):
                omitidos_ya_enviado += 1
                detalles.append({"cedula": cedula_norm, "motivo": "ya_enviado"})
                continue

            try:
                datos = obtener_datos_estado_cuenta_cliente(
                    db,
                    cedula_norm,
                    excluir_prestamos_liquidados_y_desistimiento=True,
                )
            except Exception as e:
                logger.exception(
                    "recibos: error cargando datos estado de cuenta (obtener_datos_estado_cuenta_cliente) cedula_norm=%s",
                    cedula_norm,
                )
                omitidos_error_estado_cuenta += 1
                detalles.append(
                    {
                        "cedula": cedula_norm,
                        "motivo": "error_carga_datos_ec",
                        "error": str(e)[:500],
                    }
                )
                continue

            if not datos:
                omitidos_sin_datos += 1
                detalles.append({"cedula": cedula_norm, "motivo": "sin_datos_estado_cuenta"})
                continue

            emails = datos.get("emails")
            if not isinstance(emails, list) or not emails:
                omitidos_sin_email += 1
                detalles.append({"cedula": cedula_norm, "motivo": "sin_email"})
                continue

            email0 = (emails[0] or "").strip() if emails else ""
            bloq_cli, motivo_cli = cliente_bloqueado_para_notificacion(
                db, cedula=cedula_norm, email=email0
            )
            if bloq_cli:
                omitidos_desistimiento += 1
                detalles.append(
                    {
                        "cedula": cedula_norm,
                        "motivo": (motivo_cli or "LIQUIDADO_O_DESISTIMIENTO").lower(),
                    }
                )
                continue

            cedula_raw_ventana = next(
                (
                    (p.get("cedula") or "").strip()
                    for p in pagos
                    if (p.get("cedula_normalizada") or "").strip() == cedula_norm
                ),
                "",
            )
            cedula_display = (datos.get("cedula_display") or "").strip()
            cedula_para_comparar = cedula_display or cedula_raw_ventana
            if texto_cedula_comparable_bd(cedula_para_comparar) != cedula_norm:
                logger.warning(
                    "recibos: cédula EC vs ventana difiere; se envía con cedula_norm=%s "
                    "cedula_cliente=%s cedula_pago_ventana=%s",
                    cedula_norm,
                    cedula_display or "(vacío)",
                    cedula_raw_ventana or "(vacío)",
                )

            cedula_pdf = cedula_display or cedula_raw_ventana or cedula_norm
            nombre = (datos.get("nombre") or "").strip()
            fecha_corte = datos.get("fecha_corte") or fecha_dia
            if isinstance(fecha_corte, datetime):
                fecha_corte_d = fecha_corte.date()
            else:
                fecha_corte_d = fecha_corte if isinstance(fecha_corte, date) else fecha_dia

            asunto = f"Estado de cuenta - {fecha_corte_d.isoformat()} (Recibos)"
            html_body = _cuerpo_html_recibos_confirmacion(db)
            body_plain = (
                "Confirmación de pago – RapiCredit. Adjunto: estado de cuenta actualizado (PDF). "
                f"Cédula: {cedula_pdf}. Fecha de corte: {fecha_corte_d.isoformat()}."
            )

            base_pdf, tok_pdf = base_url_y_token_recibo_para_pdf_estado_cuenta(cedula_norm)
            if not base_pdf and not recibos_pdf_sin_base_url_logged:
                logger.info(
                    "recibos: sin URL pública de API resolvible (BACKEND_PUBLIC_URL, o mismo host desde "
                    "FRONTEND_PUBLIC_URL / GOOGLE_REDIRECT_URI): el PDF adjunto no incluirá enlaces «Ver recibo»."
                )
                recibos_pdf_sin_base_url_logged = True

            try:
                recibos = obtener_recibos_cliente_estado_cuenta(db, cedula_norm)
                pdf_bytes = generar_pdf_estado_cuenta(
                    cedula=cedula_pdf,
                    nombre=nombre,
                    prestamos=datos.get("prestamos_list") or [],
                    fecha_corte=fecha_corte_d,
                    amortizaciones_por_prestamo=datos.get("amortizaciones_por_prestamo") or [],
                    pagos_realizados=datos.get("pagos_realizados") or [],
                    recibos=recibos,
                    recibo_token=tok_pdf,
                    base_url=base_pdf,
                )
            except Exception as e:
                logger.exception(
                    "recibos: error generando PDF estado de cuenta cedula_norm=%s",
                    cedula_norm,
                )
                omitidos_error_estado_cuenta += 1
                detalles.append(
                    {
                        "cedula": cedula_norm,
                        "motivo": "error_generacion_pdf_ec",
                        "error": str(e)[:500],
                    }
                )
                continue

            if not pdf_bytes or len(pdf_bytes) < 8 or not pdf_bytes.startswith(b"%PDF"):
                logger.error(
                    "recibos: PDF invalido o vacio cedula_norm=%s len=%s",
                    cedula_norm,
                    len(pdf_bytes or b""),
                )
                omitidos_error_estado_cuenta += 1
                detalles.append({"cedula": cedula_norm, "motivo": "pdf_invalido_ec"})
                continue

            fname_seguro = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in cedula_pdf)[:80]
            fname = f"estado_cuenta_{fname_seguro.replace('-', '_')}.pdf"
            to_list = [e.strip() for e in emails if e and isinstance(e, str) and "@" in e.strip()]

            resumen_ced = _resumen_pagos_de_cedula(pagos, cedula_norm)
            if solo_simular:
                mp_prueba, emails_muestra = get_modo_pruebas_email(servicio="recibos")
                n_pagos_ced = int(resumen_ced["pagos_en_ventana"])
                if mp_prueba and emails_muestra:
                    smtp_meta_sim: Dict[str, Any] = {}
                    ok_sim, err_sim = send_email(
                        to_list,
                        asunto,
                        body_plain,
                        body_html=html_body,
                        attachments=[(fname, pdf_bytes)],
                        servicio="recibos",
                        tipo_tab="recibos",
                        respetar_destinos_manuales=False,
                        smtp_session_metadata=smtp_meta_sim,
                    )
                    detalles.append(
                        {
                            "cedula": cedula_norm,
                            "motivo": "simulacion_muestra_smtp_ok" if ok_sim else "simulacion_muestra_smtp_fallo",
                            "error": None if ok_sim else (err_sim or "")[:500],
                            "pdf_bytes": len(pdf_bytes),
                            "emails_cliente": emails,
                            "emails_muestra_modo_pruebas": emails_muestra,
                            "pagos_en_ventana": n_pagos_ced,
                            "pagos_ids": resumen_ced["pagos_ids"],
                            "prestamo_ids": resumen_ced["prestamo_ids"],
                        }
                    )
                else:
                    detalles.append(
                        {
                            "cedula": cedula_norm,
                            "motivo": "simulacion_ok",
                            "emails": emails,
                            "pdf_bytes": len(pdf_bytes),
                            "pagos_en_ventana": n_pagos_ced,
                            "pagos_ids": resumen_ced["pagos_ids"],
                            "prestamo_ids": resumen_ced["prestamo_ids"],
                            "nota": "Active modo pruebas Recibos y correos de prueba en Configuración > Email para enviar muestra SMTP con el mismo PDF y HTML.",
                        }
                    )
                continue

            smtp_meta: Dict[str, Any] = {}
            ok, err = send_email(
                to_list,
                asunto,
                body_plain,
                body_html=html_body,
                attachments=[(fname, pdf_bytes)],
                servicio="recibos",
                tipo_tab="recibos",
                respetar_destinos_manuales=False,
                smtp_session_metadata=smtp_meta,
            )
            email_log = ", ".join(to_list)[:255] if to_list else ""
            pid_log: Optional[int] = None
            if len(resumen_ced["prestamo_ids"]) == 1:
                pid_log = int(resumen_ced["prestamo_ids"][0])
            else:
                pl = datos.get("prestamos_list") or []
                if pl and isinstance(pl[0], dict):
                    try:
                        raw_id = pl[0].get("id")
                        pid_log = int(raw_id) if raw_id is not None else None
                    except (TypeError, ValueError):
                        pid_log = None
            db.add(
                EnvioNotificacion(
                    tipo_tab="recibos",
                    asunto=(asunto or "")[:500],
                    email=email_log,
                    nombre=(nombre or "")[:255],
                    cedula=(cedula_display or cedula_norm)[:50],
                    exito=bool(ok),
                    error_mensaje=None if ok else (err or "")[:5000],
                    prestamo_id=pid_log,
                    correlativo=None,
                    mensaje_texto=(body_plain or "")[:8000] if body_plain else None,
                    metadata_tecnica=smtp_meta if smtp_meta else None,
                )
            )
            if ok:
                enviados += 1
                _registrar_envio_recibos(
                    db,
                    cedula_norm=cedula_norm,
                    fecha_dia=fecha_dia,
                    pagos=pagos,
                    corte=corte_envio,
                )
                detalles.append(
                    {
                        "cedula": cedula_norm,
                        "motivo": "enviado",
                        "emails": emails,
                        "pagos_en_ventana": resumen_ced["pagos_en_ventana"],
                        "pagos_ids": resumen_ced["pagos_ids"],
                        "prestamo_ids": resumen_ced["prestamo_ids"],
                    }
                )
            else:
                fallidos += 1
                detalles.append(
                    {
                        "cedula": cedula_norm,
                        "motivo": "fallo_smtp",
                        "error": (err or "")[:500],
                        "pagos_en_ventana": resumen_ced["pagos_en_ventana"],
                        "pagos_ids": resumen_ced["pagos_ids"],
                        "prestamo_ids": resumen_ced["prestamo_ids"],
                    }
                )
        finally:
            procesados_cedulas += 1
            _emit_progreso()

    if not solo_simular and (enviados or fallidos):
        try:
            db.commit()
        except Exception as e:
            db.rollback()
            logger.exception("recibos: commit tras envíos: %s", e)
            raise

    if not solo_simular:
        from app.services.notificaciones_ultimo_envio_por_caso import (
            persistir_kpi_resultado_envio,
        )

        persistir_kpi_resultado_envio(
            db,
            "RECIBOS",
            {
                "cedulas_distintas": len(cedulas),
                "enviados": enviados,
                "total_en_lista": len(cedulas),
            },
        )

    return {
        "fecha_dia": fecha_dia.isoformat(),
        "slot": RECIBOS_VENTANA_SLOT,
        "solo_simular": solo_simular,
        "sin_casos_en_ventana": False,
        "pagos_en_ventana": len(pagos),
        "cedulas_distintas": len(cedulas),
        "enviados": enviados,
        "fallidos": fallidos,
        "omitidos_sin_email": omitidos_sin_email,
        "omitidos_ya_enviado": omitidos_ya_enviado,
        "omitidos_desistimiento": omitidos_desistimiento,
        "omitidos_sin_datos": omitidos_sin_datos,
        "omitidos_error_estado_cuenta": omitidos_error_estado_cuenta,
        "omitidos_cedula_desalineada": omitidos_cedula_desalineada,
        "detalles": detalles[:200],
    }


def enviar_correo_prueba_recibos_datos_reales(
    db: Session,
    *,
    email_destino: str,
    fecha_dia: date,
    html_plantilla_override: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Correo de prueba desde Configuración Recibos: mismo PDF y mismas reglas que el envío real, tomando el
    **primer** cliente en orden de lote (cédulas distintas en ventana) que cumpla validaciones del job.

    HTML: si ``html_plantilla_override`` viene relleno (API avanzada), se usa tal cual; si no, **la misma
    plantilla que ``ejecutar_recibos_envio_slot``** — ``_cuerpo_html_recibos_confirmacion(db)`` (BD
    ``recibos_plantilla_correo_html`` o archivo). Tras ``send_email``, el cuerpo pasa por
    ``preparar_body_html_para_mime`` (igual que la vista previa admin).

    El mensaje se envía **solo** a ``email_destino``, no a los correos del cliente. No escribe
    ``recibos_email_envio`` ni ``envios_notificacion`` (un solo SMTP de muestra).
    """
    dest = (email_destino or "").strip()
    if not dest or "@" not in dest:
        return {"success": False, "mensaje": "Indique un correo de destino válido."}
    if dest.lower() == "itmaster@rapicreditca.com":
        return {
            "success": False,
            "mensaje": (
                "No use itmaster@ como destino de prueba Recibos. "
                "Indique notificaciones@rapicreditca.com (o el correo del cliente). "
                "La CCO a cobranza@ se aplica automaticamente."
            ),
        }

    pagos = listar_pagos_recibos_ventana(
        db,
        fecha_dia=fecha_dia,
        excluir_cedulas_ya_enviadas=True,
    )
    cedulas = _cedulas_distintas_desde_pagos(pagos)
    if not pagos or not cedulas:
        return {
            "success": False,
            "mensaje": (
                "No hay pagos pendientes de envío Recibos para esa fecha (Caracas); no se puede generar una muestra "
                "con datos reales. Revise el listado Recibos o la fecha de corte."
            ),
            "fecha_dia": fecha_dia.isoformat(),
            "slot": RECIBOS_VENTANA_SLOT,
        }

    intentos: List[Dict[str, Any]] = []
    prueba_pdf_sin_base_logged = False

    for cedula_norm in cedulas:
        try:
            datos = obtener_datos_estado_cuenta_cliente(
                db,
                cedula_norm,
                excluir_prestamos_liquidados_y_desistimiento=True,
            )
        except Exception as e:
            intentos.append({"cedula": cedula_norm, "motivo": "error_carga_datos_ec", "error": str(e)[:300]})
            continue

        if not datos:
            intentos.append({"cedula": cedula_norm, "motivo": "sin_datos_estado_cuenta"})
            continue

        emails = datos.get("emails")
        if not isinstance(emails, list) or not emails:
            intentos.append({"cedula": cedula_norm, "motivo": "sin_email"})
            continue

        email0 = (emails[0] or "").strip() if emails else ""
        bloq_cli, motivo_cli = cliente_bloqueado_para_notificacion(
            db, cedula=cedula_norm, email=email0
        )
        if bloq_cli:
            intentos.append(
                {
                    "cedula": cedula_norm,
                    "motivo": (motivo_cli or "LIQUIDADO_O_DESISTIMIENTO").lower(),
                }
            )
            continue

        cedula_raw_ventana = next(
            (
                (p.get("cedula") or "").strip()
                for p in pagos
                if (p.get("cedula_normalizada") or "").strip() == cedula_norm
            ),
            "",
        )
        cedula_display = (datos.get("cedula_display") or "").strip()
        cedula_para_comparar = cedula_display or cedula_raw_ventana
        if texto_cedula_comparable_bd(cedula_para_comparar) != cedula_norm:
            logger.warning(
                "recibos prueba: cédula EC vs ventana difiere; cedula_norm=%s",
                cedula_norm,
            )

        cedula_pdf = cedula_display or cedula_raw_ventana or cedula_norm
        nombre = (datos.get("nombre") or "").strip()
        fecha_corte = datos.get("fecha_corte") or fecha_dia
        if isinstance(fecha_corte, datetime):
            fecha_corte_d = fecha_corte.date()
        else:
            fecha_corte_d = fecha_corte if isinstance(fecha_corte, date) else fecha_dia

        asunto = f"[Prueba] Estado de cuenta - {fecha_corte_d.isoformat()} (Recibos)"
        raw_ov = (html_plantilla_override or "").strip()
        html_body = raw_ov if raw_ov else _cuerpo_html_recibos_confirmacion(db)
        body_plain = (
            "Confirmación de pago – RapiCredit. Adjunto: estado de cuenta actualizado (PDF). "
            f"Cédula: {cedula_pdf}. Fecha de corte: {fecha_corte_d.isoformat()}."
        )

        base_pdf, tok_pdf = base_url_y_token_recibo_para_pdf_estado_cuenta(cedula_norm)
        if not base_pdf and not prueba_pdf_sin_base_logged:
            logger.info(
                "recibos (prueba PDF): sin URL pública de API resolvible; sin enlaces «Ver recibo» en el adjunto."
            )
            prueba_pdf_sin_base_logged = True

        try:
            recibos = obtener_recibos_cliente_estado_cuenta(db, cedula_norm)
            pdf_bytes = generar_pdf_estado_cuenta(
                cedula=cedula_pdf,
                nombre=nombre,
                prestamos=datos.get("prestamos_list") or [],
                fecha_corte=fecha_corte_d,
                amortizaciones_por_prestamo=datos.get("amortizaciones_por_prestamo") or [],
                pagos_realizados=datos.get("pagos_realizados") or [],
                recibos=recibos,
                recibo_token=tok_pdf,
                base_url=base_pdf,
            )
        except Exception as e:
            intentos.append(
                {"cedula": cedula_norm, "motivo": "error_generacion_pdf_ec", "error": str(e)[:300]}
            )
            continue

        if not pdf_bytes or len(pdf_bytes) < 8 or not pdf_bytes.startswith(b"%PDF"):
            intentos.append({"cedula": cedula_norm, "motivo": "pdf_invalido_ec"})
            continue

        fname_seguro = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in cedula_pdf)[:80]
        fname = f"estado_cuenta_{fname_seguro.replace('-', '_')}.pdf"

        ok, err = send_email(
            [dest],
            asunto,
            body_plain,
            body_html=html_body,
            attachments=[(fname, pdf_bytes)],
            servicio="recibos",
            tipo_tab="recibos",
            respetar_destinos_manuales=True,
        )
        if ok:
            return {
                "success": True,
                "mensaje": (
                    "Muestra enviada: mismo HTML y PDF que Recibos, datos del primer cliente válido en la ventana; "
                    f"destino solo {dest} (no se usó el correo del cliente como To)."
                ),
                "email_destino": dest,
                "fecha_dia": fecha_dia.isoformat(),
                "slot": RECIBOS_VENTANA_SLOT,
                "cedula_normalizada": cedula_norm,
                "cedula_muestra": cedula_pdf,
                "nombre_cliente": nombre or None,
                "emails_cliente_ficha": emails,
                "pdf_bytes": len(pdf_bytes),
            }
        return {
            "success": False,
            "mensaje": err or "Error SMTP al enviar la muestra.",
            "email_destino": dest,
            "fecha_dia": fecha_dia.isoformat(),
            "cedula_intento": cedula_norm,
            "smtp_error": (err or "")[:500],
        }

    return {
        "success": False,
        "mensaje": (
            "Ninguna cédula en la ventana pudo usarse como muestra (mismas reglas que el envío real: "
            "datos de estado de cuenta, email en ficha, alineación de cédula, etc.)."
        ),
        "fecha_dia": fecha_dia.isoformat(),
        "slot": RECIBOS_VENTANA_SLOT,
        "cedulas_en_ventana": len(cedulas),
        "intentos_resumen": intentos[:15],
    }


def job_recibos_programado_caracas(
    db: Session, *, max_cedulas: Optional[int] = None
) -> None:
    """Misma lógica que un envío manual del día hoy (Caracas); útil para scripts o pruebas sin cron."""
    ejecutar_recibos_envio_slot(
        db, fecha_dia=hoy_negocio(), solo_simular=False, max_cedulas=max_cedulas
    )


def job_recibos_1500(db: Session) -> None:
    """Compatibilidad: antes 15:00; delega al job diario actual."""
    job_recibos_programado_caracas(db)
