"""
Lógica compartida del reporte de pago (formulario público + Infopagos).

Mantiene reglas y textos alineados con los endpoints en
`app.api.v1.endpoints.cobros_publico.routes` sin acoplar a APIRouter.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from time import perf_counter
from typing import Optional, Tuple

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from app.core.documento import normalize_documento
from app.models.pago_reportado import PagoReportado
from app.models.prestamo import Prestamo
from app.services.tasa_cambio_service import (
    fecha_hoy_caracas,
    mensaje_sin_tasa_para_fuente,
    normalizar_fuente_tasa,
    obtener_tasa_por_fecha,
    valor_tasa_para_fuente,
)
from app.services.cobros.cedula_reportar_bs_service import (
    cedula_autorizada_para_bs,
    fuente_tasa_bs_efectiva_para_cedula,
)
from app.services.pagos_gmail.parse_campos_comprobante import (
    clave_numero_operacion_canonico,
    fusionar_validacion_reglas_monto_alto_escaneo,
    monto_requiere_revision_manual,
    sanitizar_numero_operacion_comprobante,
)

logger = logging.getLogger(__name__)


FECHA_MARCADOR_REVISION_COBROS = date(1970, 1, 1)


def resolver_fecha_pago_si_marcador_tecnico(
    fecha_pago: date,
    *,
    numero_operacion: str = "",
    observacion: Optional[str] = None,
) -> Tuple[date, Optional[str]]:
    """
    Sustituye el marcador tecnico 1970-01-01 (OCR incompleto del formulario publico).

    1) Intenta fecha embebida en codigo DCME Mercantil (numero/observacion).
    2) Si no hay evidencia, usa hoy Caracas y devuelve nota para observacion.
    """
    if fecha_pago != FECHA_MARCADOR_REVISION_COBROS:
        return fecha_pago, None

    from app.services.pagos_gmail.parse_campos_comprobante import (
        inferir_fecha_pago_mercantil_desde_texto,
        parse_fecha_comprobante,
    )

    blob = f"{numero_operacion or ''}\n{observacion or ''}"
    ddmm = inferir_fecha_pago_mercantil_desde_texto(blob)
    if ddmm:
        parsed = parse_fecha_comprobante(ddmm)
        if parsed is not None and parsed != FECHA_MARCADOR_REVISION_COBROS:
            return parsed, None

    nota = "[FECHA_PROVISIONAL_REPORTE:sustituye_marcador_1970]"
    return fecha_hoy_caracas(), nota


def _elapsed_ms(start_perf: float) -> float:
    return round((perf_counter() - start_perf) * 1000, 2)

ALLOWED_COMPROBANTE_TYPES = frozenset(
    {
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/webp",
        "image/heic",
        "image/heif",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/msword",
    }
)
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB
DUPLICADO_NUMERO_OP_VENTANA_MIN = 10

# Solo estos estados deben bloquear un nuevo envío con el mismo número de operación en la ventana
# anti-doble-click. Excluye:
# - eliminado_duplicado: sigue en BD pero no es un "reporte activo"; ignorarlo evita falsos
#   "ya duplicado" cuando el listado de cobros / pestañas no lo muestra.
# - rechazado: cobranzas rechazó el reporte; el cliente debe poder reenviar el mismo Nº de operación.
# - importado: el reporte ya se materializó en cartera; la colisión real se decide con `pagos`
#   (p. ej. `pago_reportado_colisiona_tabla_pagos` en escáner). Si operación borró los pagos
#   del préstamo («reemplazar pagos») pero el reportado sigue "importado", incluirlo aquí
#   bloqueaba reenvíos válidos en la misma ventana de minutos.
_ESTADOS_VENTANA_DUPLICADO_NUM_OP = (
    "pendiente",
    "en_revision",
    "aprobado",
)


def _es_banco_mercantil(nombre_banco: Optional[str]) -> bool:
    return "mercantil" in (nombre_banco or "").strip().lower()

MAGIC_JPEG = bytes([0xFF, 0xD8, 0xFF])
MAGIC_PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])
MAGIC_PDF = bytes([0x25, 0x50, 0x44, 0x46])  # %PDF
MAGIC_WEBP = bytes([0x52, 0x49, 0x46, 0x46])  # RIFF....WEBP

ERROR_TASA_BS_NO_REGISTRADA = (
    "No hay tasa de cambio para la fecha de pago {fp} y la fuente elegida (BCV, Euro o Binance). "
    "Un administrador debe registrarla en Tasas de cambio para esa fecha antes de reportar en bolívares."
)
ERROR_BS_NO_AUTORIZADO = (
    "Observación: Bolívares. No puede enviar pago en Bolívares; su cédula no está autorizada. Use USD."
)

MIN_MONTO_BS_REPORTAR = 1.0
MAX_MONTO_BS_REPORTAR = 10_000_000.0


def aplicar_revision_manual_por_monto_alto_en_reportado(
    *,
    monto: float,
    moneda_upper: str,
    pr: PagoReportado,
) -> bool:
    """
    Si aplica excepcion de negocio (BS o monto > umbral), anota el reporte y devuelve True
    (el caller debe forzar estado en_revision / falla_validadores).
    """
    from app.services.pagos_gmail.parse_campos_comprobante import (
        reportado_exento_autoconciliacion,
        mensaje_excepcion_autoconciliacion,
    )

    if not reportado_exento_autoconciliacion(monto, moneda=moneda_upper):
        return False
    extra = mensaje_excepcion_autoconciliacion(monto, moneda=moneda_upper)
    prev = (getattr(pr, "gemini_comentario", None) or "").strip()
    pr.gemini_comentario = (f"{prev} {extra}".strip() if prev else extra)[:500]
    return True


def validar_monto_reporte_publico(monto: float, moneda_upper: str) -> Optional[str]:
    """Si moneda BS, rango Bs autorizado; si USD/USDT, limite general. None = OK."""
    if moneda_upper == "BS":
        if monto < MIN_MONTO_BS_REPORTAR or monto > MAX_MONTO_BS_REPORTAR:
            return (
                f"Monto en bolivares debe estar entre "
                f"{MIN_MONTO_BS_REPORTAR:,.0f} y {MAX_MONTO_BS_REPORTAR:,.0f} Bs. "
                "(cedula autorizada para pagos en bolivares)."
            )
        return None
    if monto <= 0 or monto > 999_999_999.99:
        return "Monto no valido."
    return None


def referencia_display(referencia_interna: str) -> str:
    ref = (referencia_interna or "").strip()
    if not ref:
        return "-"
    return ref if ref.startswith("#") else f"#{ref}"


def prestamos_aprobados_del_cliente(db: Session, cliente_id: int) -> list:
    """
    Prestamo(s) destino para reporte web / Infopagos (portal).

    Solo APROBADO. Portal no usa LIQUIDADO/DESISTIMIENTO.
    """
    t = Prestamo.__table__
    est_norm = func.upper(func.trim(func.coalesce(t.c.estado, "")))
    rows = db.execute(
        select(t.c.id)
        .where(
            t.c.cliente_id == cliente_id,
            est_norm == "APROBADO",
        )
        .order_by(t.c.id)
    ).all()
    return [int(r[0]) for r in rows]


def prestamos_cerrados_staff_del_cliente(db: Session, cliente_id: int) -> list:
    """LIQUIDADO / DESISTIMIENTO del cliente (destino staff al aprobar en Cobros)."""
    t = Prestamo.__table__
    est_norm = func.upper(func.trim(func.coalesce(t.c.estado, "")))
    rows = db.execute(
        select(t.c.id)
        .where(
            t.c.cliente_id == cliente_id,
            est_norm.in_(("LIQUIDADO", "DESISTIMIENTO", "DESESTIMADO", "DESISTIDO")),
        )
        .order_by(t.c.id.desc())
    ).all()
    return [int(r[0]) for r in rows]


MSG_PORTAL_PAGO_DESISTIMIENTO = (
    "No puede cargar pagos en línea: su crédito está en estado de desistimiento "
    "(desestimado). Comuníquese con RapiCredit / cobranza."
)
MSG_PORTAL_PAGO_SIN_APROBADO = (
    "No puede cargar pagos: no tiene un crédito APROBADO activo. "
    "Los créditos liquidados no admiten carga de pagos desde el portal. "
    "Contacte a RapiCredit / cobranza."
)
MSG_PORTAL_PAGO_SIN_APROBADO_GENERICO = (
    "No puede cargar pagos: no tiene un crédito APROBADO activo. "
    "Contacte a RapiCredit / cobranza."
)


def _cliente_sin_aprobado_mensaje_portal(db: Session, cliente_id: int) -> str:
    """Mensaje cuando no hay préstamo APROBADO (portal reporte de pago)."""
    from app.services.notificaciones_exclusion_desistimiento import (
        cliente_tiene_prestamo_desistimiento,
    )

    if cliente_tiene_prestamo_desistimiento(db, cliente_id):
        t = Prestamo.__table__
        est_norm = func.upper(func.trim(func.coalesce(t.c.estado, "")))
        tiene_aprob_o_liq = db.scalar(
            select(func.count())
            .select_from(t)
            .where(
                t.c.cliente_id == cliente_id,
                est_norm.in_(("APROBADO", "LIQUIDADO")),
            )
        )
        if not (tiene_aprob_o_liq or 0):
            return MSG_PORTAL_PAGO_DESISTIMIENTO
    t = Prestamo.__table__
    est_norm = func.upper(func.trim(func.coalesce(t.c.estado, "")))
    tiene_liquidado = db.scalar(
        select(func.count())
        .select_from(t)
        .where(t.c.cliente_id == cliente_id, est_norm == "LIQUIDADO")
    )
    if (tiene_liquidado or 0) > 0:
        return MSG_PORTAL_PAGO_SIN_APROBADO
    return MSG_PORTAL_PAGO_SIN_APROBADO_GENERICO


def error_si_no_puede_reportar_en_web(
    prestamos_aprobados: list,
    db: Optional[Session] = None,
    cliente_id: Optional[int] = None,
) -> Optional[str]:
    """
    El formulario web asigna el pago a un unico prestamo APROBADO.
    DESISTIMIENTO y LIQUIDADO no pueden reportar pagos desde el portal.
    """
    if len(prestamos_aprobados) == 0:
        if db is not None and cliente_id is not None:
            return _cliente_sin_aprobado_mensaje_portal(db, int(cliente_id))
        return MSG_PORTAL_PAGO_SIN_APROBADO
    if len(prestamos_aprobados) > 1:
        return (
            "Su cedula tiene mas de un credito APROBADO; "
            "el reporte en linea no esta disponible. "
            "Contacte a RapiCredit / cobranza para indicar a que credito corresponde el pago."
        )
    return None


def resolver_prestamo_id_para_aprobar_reportado(
    db: Session,
    cliente_id: int,
    user=None,
) -> int:
    """
    Destino al aprobar en Cobros (staff):

    1) Unico APROBADO si existe
    2) Si no hay APROBADO y el usuario es staff: un LIQUIDADO/DESISTIMIENTO
    3) Si hay varios APROBADO o varios cerrados sin APROBADO: error
    """
    from fastapi import HTTPException

    from app.services.pagos_desistimiento_politica import (
        usuario_puede_cargar_pago_desistimiento_a_cartera,
    )

    aprobados = prestamos_aprobados_del_cliente(db, cliente_id)
    if len(aprobados) == 1:
        return int(aprobados[0])
    if len(aprobados) > 1:
        raise HTTPException(
            status_code=400,
            detail=(
                "La cedula tiene mas de un credito APROBADO; "
                "indique a cual corresponde el pago antes de aprobar."
            ),
        )

    if not usuario_puede_cargar_pago_desistimiento_a_cartera(user):
        err = error_si_no_puede_reportar_en_web(aprobados)
        raise HTTPException(status_code=400, detail=err or "No hay credito operativo.")

    cerrados = prestamos_cerrados_staff_del_cliente(db, cliente_id)
    if len(cerrados) == 1:
        return int(cerrados[0])
    if len(cerrados) == 0:
        raise HTTPException(
            status_code=400,
            detail=(
                "No se encontro credito APROBADO, LIQUIDADO ni DESISTIMIENTO "
                "para esta cedula."
            ),
        )
    # Varios cerrados: tomar el mas reciente (id desc ya ordenado).
    return int(cerrados[0])



def reportado_datos_cargables_a_cartera(pr: PagoReportado) -> bool:
    """
    True si el reportado tiene datos de negocio reales para crear fila en `pagos`.

    Excluye marcadores tecnicos de OCR incompleto (REVISION_MANUAL, REV-MANUAL-*,
    monto 0.01, fecha 1970). No implica aplicar cascada a cuotas.
    """
    if pr is None:
        return False
    inst = (getattr(pr, "institucion_financiera", None) or "").strip().upper()
    if not inst or inst in {"REVISION_MANUAL", "REVISION MANUAL"}:
        return False
    num = (getattr(pr, "numero_operacion", None) or "").strip().upper()
    if not num or num.startswith("REV-MANUAL"):
        return False
    try:
        monto = float(getattr(pr, "monto", None) or 0)
    except (TypeError, ValueError):
        return False
    if monto < 1.0:
        return False
    fp = getattr(pr, "fecha_pago", None)
    if fp is None or fp == FECHA_MARCADOR_REVISION_COBROS:
        return False
    return True


def intentar_importar_reportado_automatico(
    db: Session,
    pr: PagoReportado,
    referencia: str,
    log_tag: str,
) -> AutoImportResultado:
    """
    Carga el reportado a cartera (`pagos`) cuando corresponde.

    - Solo ``aprobado`` (paso validadores): crea Pago + cascada de **ese** pago
      y autoconcilia (no FIFO de prestamo).
    - ``en_revision`` / falla validadores / monto > umbral: NO auto-importa;
      queda en cola manual. Si el comprobante ya existe en ``pagos``, cierra como
      ``importado`` (sin duplicar).
    - marcadores OCR (REVISION_MANUAL / 0.01 / 1970): no inventa pago.
    - Si se crea pago pero la cascada no aplica a cuotas: vuelve a ``en_revision``
      (nada en limbo como importado/conciliado sin cuota_pagos).

    Fallos solo en log (no rompe la respuesta al cliente).
    """
    started_total = perf_counter()
    if pr is None:
        return AutoImportResultado(total_ms=_elapsed_ms(started_total))
    estado0 = (getattr(pr, "estado", None) or "").strip()
    # Si ya hay pago en cartera, cerrar el reporte aunque no este en "aprobado"
    # (p. ej. quedo en_revision/aprobado por un flujo anterior).
    if estado0 in ("aprobado", "en_revision", "pendiente"):
        try:
            from app.services.cobros.pago_reportado_documento import (
                pago_reportado_colisiona_tabla_pagos,
            )

            if pago_reportado_colisiona_tabla_pagos(db, pr):
                pr.estado = "importado"
                pr.falla_validadores_manual = False
                db.add(pr)
                db.commit()
                logger.info(
                    "[%s] Reportado ref=%s marcado importado (comprobante ya en pagos, estado previo=%s).",
                    log_tag,
                    referencia,
                    estado0,
                )
                return AutoImportResultado(
                    ya_existia_en_pagos=True,
                    total_ms=_elapsed_ms(started_total),
                )
        except Exception as e:
            logger.warning(
                "[%s] No se pudo reconciliar colision previa ref=%s: %s",
                log_tag,
                referencia,
                e,
            )
            try:
                db.rollback()
            except Exception:
                pass
    # Solo aprobado (validadores OK y monto bajo umbral) entra a cartera automaticamente.
    # en_revision = cola manual: no inventar pago ni cascada.
    if estado0 != "aprobado":
        return AutoImportResultado(total_ms=_elapsed_ms(started_total))

    # Anti-limbo: no intentar cargar marcadores OCR / monto umbral; demote a cola manual.
    try:
        mon0 = (getattr(pr, "moneda", None) or "BS").strip().upper()
        if mon0 == "USDT":
            mon0 = "USD"
        monto0 = float(getattr(pr, "monto", None) or 0)
    except (TypeError, ValueError):
        mon0, monto0 = "BS", 0.0
    from app.services.cobros.binance_aprobacion_automatica import (
        binance_moneda_es_bolivares,
        es_reportado_binance,
    )

    binance_bs = es_reportado_binance(pr) and binance_moneda_es_bolivares(pr)
    if (
        (not reportado_datos_cargables_a_cartera(pr))
        or aplicar_revision_manual_por_monto_alto_en_reportado(
            monto=monto0,
            moneda_upper=mon0,
            pr=pr,
        )
        or binance_bs
    ):
        try:
            pr.estado = "en_revision"
            pr.falla_validadores_manual = True
            if binance_bs:
                from app.services.cobros.binance_aprobacion_automatica import (
                    OBS_BINANCE_MONEDA_BS,
                )

                nota = OBS_BINANCE_MONEDA_BS
            else:
                nota = (
                    "Datos del recibo incompletos o marcadores OCR "
                    "(institución/operación/monto/fecha); no se pudo cargar a cartera."
                )
            prev_obs = (getattr(pr, "observacion", None) or "").strip()
            if nota[:40] not in prev_obs:
                pr.observacion = (
                    f"{prev_obs} / {nota}".strip(" /") if prev_obs else nota
                )[:2000]
            db.add(pr)
            db.commit()
            logger.info(
                "[%s] Auto-import omitido (no cargable / umbral) ref=%s → en_revision",
                log_tag,
                referencia,
            )
        except Exception as demote_err:
            logger.warning(
                "[%s] No se pudo demote no-cargable ref=%s: %s",
                log_tag,
                referencia,
                demote_err,
            )
            try:
                db.rollback()
            except Exception:
                pass
        return AutoImportResultado(
            error="datos_no_cargables_o_umbral",
            total_ms=_elapsed_ms(started_total),
        )

    lookup_ms = 0.0
    importar_pago_ms = 0.0
    cascada_ms = 0.0
    commit_ms = 0.0
    try:
        from app.models.pago import Pago
        from app.api.v1.endpoints.pagos import importar_un_pago_reportado_a_pagos, _aplicar_pago_a_cuotas_interno
        from app.services.cobros.pago_reportado_documento import (
            claves_documento_pago_para_reportado,
            pago_reportado_colisiona_tabla_pagos,
        )

        lookup_started = perf_counter()
        db.refresh(pr)
        if pago_reportado_colisiona_tabla_pagos(db, pr):
            lookup_ms = _elapsed_ms(lookup_started)
            pr.estado = "importado"
            pr.falla_validadores_manual = False
            db.add(pr)
            commit_started = perf_counter()
            db.commit()
            commit_ms = _elapsed_ms(commit_started)
            result = AutoImportResultado(
                ya_existia_en_pagos=True,
                lookup_ms=lookup_ms,
                commit_ms=commit_ms,
                total_ms=_elapsed_ms(started_total),
            )
            logger.info(
                "[%s] Reportado marcado importado ref=%s: ya existe un pago con el mismo comprobante "
                "(no se duplica fila en pagos).",
                log_tag,
                referencia,
            )
            logger.info(
                "[%s_TIMING] ref=%s autoimport=colision_existente lookup_ms=%s importar_pago_ms=%s "
                "cascada_ms=%s commit_ms=%s total_ms=%s",
                log_tag,
                referencia,
                result.lookup_ms,
                result.importar_pago_ms,
                result.cascada_ms,
                result.commit_ms,
                result.total_ms,
            )
            return result
        claves_pr = claves_documento_pago_para_reportado(pr)
        docs_bd: set[str] = set()
        if claves_pr:
            rows = db.execute(
                select(Pago.numero_documento).where(Pago.numero_documento.in_(claves_pr))
            ).scalars().all()
            docs_bd = {str(x) for x in rows if x}
        lookup_ms = _elapsed_ms(lookup_started)

        usuario = "infopagos@rapicredit" if log_tag == "INFOPAGOS" else "cobros-publico@rapicredit"

        importar_started = perf_counter()
        res = importar_un_pago_reportado_a_pagos(
            db,
            pr,
            usuario_email=usuario,
            documentos_ya_en_bd=docs_bd,
            docs_en_lote=set(),
            registrar_error_en_tabla=False,
        )
        importar_pago_ms = _elapsed_ms(importar_started)
        if not res.get("ok"):
            # No dejar el reporte en "aprobado" a medias: vuelve a cola manual para gestión.
            err_msg = (res.get("error") or "Auto-import omitido").strip()
            try:
                if (getattr(pr, "estado", None) or "").strip() == "aprobado":
                    pr.estado = "en_revision"
                    pr.falla_validadores_manual = True
                    prev = (getattr(pr, "gemini_comentario", None) or "").strip()
                    nota = f"[AUTOIMPORT] {err_msg}"[:220]
                    if nota not in prev:
                        pr.gemini_comentario = (
                            f"{prev} {nota}".strip() if prev else nota
                        )[:500]
                    # Visible en columna Observación (no solo gemini_comentario).
                    prev_obs = (getattr(pr, "observacion", None) or "").strip()
                    if nota[:80] not in prev_obs:
                        pr.observacion = (
                            f"{prev_obs} / {nota}".strip(" /") if prev_obs else nota
                        )[:2000]
                    db.add(pr)
                    db.commit()
            except Exception as demote_err:
                logger.warning(
                    "[%s] No se pudo devolver a en_revision tras auto-import omitido ref=%s: %s",
                    log_tag,
                    referencia,
                    demote_err,
                )
                try:
                    db.rollback()
                except Exception:
                    pass
            result = AutoImportResultado(
                error=res.get("error"),
                lookup_ms=lookup_ms,
                importar_pago_ms=importar_pago_ms,
                total_ms=_elapsed_ms(started_total),
            )
            logger.warning("[%s] Auto-import ref=%s omitido: %s", log_tag, referencia, res.get("error"))
            logger.info(
                "[%s_TIMING] ref=%s autoimport=omitido lookup_ms=%s importar_pago_ms=%s "
                "cascada_ms=%s commit_ms=%s total_ms=%s",
                log_tag,
                referencia,
                result.lookup_ms,
                result.importar_pago_ms,
                result.cascada_ms,
                result.commit_ms,
                result.total_ms,
            )
            return result

        pago = res["pago"]
        cascada_started = perf_counter()
        from app.services.pago_autoconciliacion import marcar_pago_autoconciliado

        try:
            _aplicar_pago_a_cuotas_interno(pago, db)
        except ValueError as e_casc:
            logger.warning(
                "[%s] Auto-import cascada parcial ref=%s pago_id=%s: %s",
                log_tag,
                referencia,
                getattr(pago, "id", None),
                e_casc,
            )
        cascada_ms = _elapsed_ms(cascada_started)
        from app.services.cuota_pago_integridad import pago_tiene_aplicaciones_cuotas

        if not pago_tiene_aplicaciones_cuotas(db, int(pago.id)):
            # Sin cuota_pagos: no marcar importado/conciliado (evita limbo).
            try:
                pago.estado = "PENDIENTE"
                pago.conciliado = False
                pago.fecha_conciliacion = None
            except Exception:
                pass
            pr.estado = "en_revision"
            pr.falla_validadores_manual = True
            prev = (getattr(pr, "gemini_comentario", None) or "").strip()
            nota = (
                "[AUTOIMPORT] Cascada sin cupo/aplicacion; queda en revision manual "
                f"(pago_id={getattr(pago, 'id', None)})."
            )
            if nota not in prev:
                pr.gemini_comentario = (f"{prev} {nota}".strip() if prev else nota)[:500]
            prev_obs = (getattr(pr, "observacion", None) or "").strip()
            if nota[:80] not in prev_obs:
                pr.observacion = (
                    f"{prev_obs} / {nota}".strip(" /") if prev_obs else nota
                )[:2000]
            commit_started = perf_counter()
            db.commit()
            commit_ms = _elapsed_ms(commit_started)
            result = AutoImportResultado(
                pago_id=getattr(pago, "id", None),
                error="cascada_sin_aplicacion",
                lookup_ms=lookup_ms,
                importar_pago_ms=importar_pago_ms,
                cascada_ms=cascada_ms,
                commit_ms=commit_ms,
                total_ms=_elapsed_ms(started_total),
            )
            logger.warning(
                "[%s] Auto-import ref=%s pago_id=%s sin cuota_pagos -> en_revision",
                log_tag,
                referencia,
                getattr(pago, "id", None),
            )
            return result

        marcar_pago_autoconciliado(pago)
        pr.falla_validadores_manual = False
        prev = (getattr(pr, "gemini_comentario", None) or "").strip()
        marca = "[CARGA_DIGITALIZACION:pago_sin_cascada_pendiente_aplicar]"
        if marca in prev:
            pr.gemini_comentario = prev.replace(marca, "").strip()[:500]
        pr.estado = "importado"
        commit_started = perf_counter()
        db.commit()
        commit_ms = _elapsed_ms(commit_started)
        result = AutoImportResultado(
            pago_id=getattr(pago, "id", None),
            lookup_ms=lookup_ms,
            importar_pago_ms=importar_pago_ms,
            cascada_ms=cascada_ms,
            commit_ms=commit_ms,
            total_ms=_elapsed_ms(started_total),
        )
        logger.info(
            "[%s] Auto-import OK ref=%s pago_id=%s cascada=si",
            log_tag,
            referencia,
            getattr(pago, "id", None),
        )
        logger.info(
            "[%s_TIMING] ref=%s autoimport=ok pago_id=%s lookup_ms=%s importar_pago_ms=%s "
            "cascada_ms=%s commit_ms=%s total_ms=%s",
            log_tag,
            referencia,
            result.pago_id,
            result.lookup_ms,
            result.importar_pago_ms,
            result.cascada_ms,
            result.commit_ms,
            result.total_ms,
        )
        try:
            from app.services.recibos_conciliacion_email_job import (
                programar_intentar_envio_recibos_tras_pagos_en_cartera,
            )

            db.refresh(pago)
            if getattr(pago, "id", None) is not None:
                programar_intentar_envio_recibos_tras_pagos_en_cartera([int(pago.id)])
        except Exception:
            logger.exception(
                "[%s] Recibos tras auto-import no bloquea ref=%s pago_id=%s",
                log_tag,
                referencia,
                getattr(pago, "id", None),
            )
        return result
    except Exception as e:
        logger.warning("[%s] Auto-import fallo ref=%s: %s", log_tag, referencia, e)
        try:
            db.rollback()
        except Exception:
            pass
        # Tras rollback, si quedó aprobado sin importar, devolver a cola manual.
        try:
            if pr is not None and (getattr(pr, "estado", None) or "").strip() == "aprobado":
                db.refresh(pr)
                if (getattr(pr, "estado", None) or "").strip() == "aprobado":
                    pr.estado = "en_revision"
                    pr.falla_validadores_manual = True
                    prev = (getattr(pr, "gemini_comentario", None) or "").strip()
                    nota = f"[AUTOIMPORT] {str(e)[:180]}"
                    if nota not in prev:
                        pr.gemini_comentario = (
                            f"{prev} {nota}".strip() if prev else nota
                        )[:500]
                    db.add(pr)
                    db.commit()
        except Exception as demote_err:
            logger.warning(
                "[%s] No se pudo devolver a en_revision tras auto-import fallo ref=%s: %s",
                log_tag,
                referencia,
                demote_err,
            )
            try:
                db.rollback()
            except Exception:
                pass
        return AutoImportResultado(
            error=str(e),
            lookup_ms=lookup_ms,
            importar_pago_ms=importar_pago_ms,
            cascada_ms=cascada_ms,
            commit_ms=commit_ms,
            total_ms=_elapsed_ms(started_total),
        )


def inferir_mime_comprobante_desde_extension(filename_raw: str) -> Optional[str]:
    """Cuando el navegador manda application/octet-stream o MIME vacío (típico en móviles)."""
    ext = (os.path.splitext(filename_raw or "")[1] or "").lower().lstrip(".")
    if not ext:
        return None
    return {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
        "gif": "image/gif",
        "heic": "image/heic",
        "heif": "image/heif",
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "doc": "application/msword",
    }.get(ext)


def mime_efectivo_comprobante_web(content_type: str, filename_raw: str) -> str:
    """Normaliza Content-Type declarado y completa desde extensión si hace falta."""
    base = (content_type or "").split(";")[0].strip().lower()
    if base in ("", "application/octet-stream", "binary/octet-stream"):
        inf = inferir_mime_comprobante_desde_extension(filename_raw)
        if inf:
            base = inf
    if base == "image/jpg":
        base = "image/jpeg"
    return base


def sanitize_filename(name: str) -> str:
    """Elimina path traversal y caracteres no seguros."""
    if not name or not name.strip():
        return "comprobante"
    name = name.strip()
    name = os.path.basename(name)
    name = re.sub(r"[^\w.\-]", "_", name)[:80]
    return name or "comprobante"


def _magic_heic_o_heif(content: bytes) -> bool:
    """HEIC/HEIF (iPhone): contenedor ISO BMFF con marca ftyp y marca menor típica."""
    if len(content) < 16:
        return False
    if content[4:8] != b"ftyp":
        return False
    blob = content[8:min(48, len(content))].lower()
    return any(m in blob for m in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"))


def inferir_mime_desde_magic(content: bytes) -> Optional[str]:
    """Detecta MIME por firma de archivo (sin confiar en Content-Type ni extensión)."""
    if len(content) < 4:
        return None
    if content[:3] == MAGIC_JPEG:
        return "image/jpeg"
    if len(content) >= 8 and content[:8] == MAGIC_PNG:
        return "image/png"
    if content[:4] == MAGIC_PDF:
        return "application/pdf"
    if (
        len(content) >= 12
        and content[:4] == MAGIC_WEBP
        and content[8:12] == b"WEBP"
    ):
        return "image/webp"
    if _magic_heic_o_heif(content):
        return "image/heic"
    if content[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    from app.services.cobros.comprobante_docx import es_doc_ole_bytes, es_docx_bytes

    if es_doc_ole_bytes(content):
        return "application/msword"
    if es_docx_bytes(content):
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return None


def validate_file_magic(content: bytes, content_type: str) -> bool:
    """Verifica que el contenido coincida con el tipo declarado (anti-spoofing)."""
    if len(content) < 4:
        return False
    ctype = (content_type or "").lower()
    if "jpeg" in ctype or "jpg" in ctype:
        return content[:3] == MAGIC_JPEG
    if "png" in ctype:
        return len(content) >= 8 and content[:8] == MAGIC_PNG
    if "pdf" in ctype:
        return content[:4] == MAGIC_PDF
    if "webp" in ctype:
        return (
            len(content) >= 12
            and content[:4] == MAGIC_WEBP
            and content[8:12] == b"WEBP"
        )
    if "heic" in ctype or "heif" in ctype:
        return _magic_heic_o_heif(content)
    if "gif" in ctype:
        return content[:6] in (b"GIF87a", b"GIF89a")
    if "wordprocessingml" in ctype or "msword" in ctype:
        from app.services.cobros.comprobante_docx import es_doc_ole_bytes, es_docx_bytes

        if es_doc_ole_bytes(content):
            return True
        return es_docx_bytes(content)
    return False


def mime_efectivo_con_firma_archivo(
    content: bytes,
    content_type: str,
    filename_raw: str,
) -> str:
    """
    MIME declarado (tipo + extensión) corregido por firma real si no cuadran.
    Evita fallos al re-escanear comprobantes guardados con Content-Type erróneo en BD.
    """
    declarado = mime_efectivo_comprobante_web(content_type or "", filename_raw)
    if validate_file_magic(content, declarado):
        return declarado
    inferido = inferir_mime_desde_magic(content)
    if inferido and validate_file_magic(content, inferido):
        return inferido
    return declarado


def _max_secuencial_referencia_dia(db: Session, hoy_str: str) -> int:
    """Maximo XXXXX ya persistido en pagos_reportados para RPC-{hoy_str}-XXXXX."""
    prefix = f"RPC-{hoy_str}-%"
    row = db.execute(
        text(
            """
            SELECT COALESCE(MAX(CAST(SUBSTRING(referencia_interna FROM 14 FOR 5) AS INTEGER)), 0)
            FROM pagos_reportados
            WHERE referencia_interna LIKE :prefix
            """
        ),
        {"prefix": prefix},
    ).scalar_one()
    return int(row or 0)


def generar_referencia_interna(db: Session) -> str:
    """
    Formato RPC-YYYYMMDD-XXXXX con XXXXX secuencial del dia (America/Caracas).

    La secuencia en BD se alinea con MAX(pagos_reportados) en cada llamada para
    tolerar rollback tras UniqueViolation y evitar desfase UTC vs Caracas.
    """
    hoy = fecha_hoy_caracas()
    hoy_str = hoy.strftime("%Y%m%d")
    hoy_iso = hoy.isoformat()
    max_existente = _max_secuencial_referencia_dia(db, hoy_str)

    try:
        db.execute(
            text(
                """
            CREATE TABLE IF NOT EXISTS secuencia_referencia_cobros (
                fecha DATE PRIMARY KEY,
                siguiente INTEGER NOT NULL DEFAULT 0
            )
        """
            )
        )
    except Exception:
        db.rollback()
        raise
    try:
        db.execute(
            text(
                """
            INSERT INTO secuencia_referencia_cobros (fecha, siguiente)
            VALUES (:fecha, :max_existente)
            ON CONFLICT (fecha) DO NOTHING
        """
            ),
            {"fecha": hoy_iso, "max_existente": max_existente},
        )
        db.execute(
            text(
                """
            UPDATE secuencia_referencia_cobros
            SET siguiente = CASE
                WHEN siguiente >= :max_existente THEN siguiente
                ELSE :max_existente
            END
            WHERE fecha = :fecha
        """
            ),
            {"fecha": hoy_iso, "max_existente": max_existente},
        )
        row = db.execute(
            text(
                """
            UPDATE secuencia_referencia_cobros
            SET siguiente = siguiente + 1
            WHERE fecha = :fecha
            RETURNING siguiente
        """
            ),
            {"fecha": hoy_iso},
        ).scalar_one()
    except Exception:
        db.rollback()
        raise
    return f"RPC-{hoy_str}-{int(row):05d}"


def validar_adjunto_comprobante_bytes(
    content: bytes,
    content_type: str,
    filename_raw: str,
    *,
    mensaje_excel_largo: bool,
) -> Tuple[Optional[str], str]:
    """
    Valida tamaño, tipo declarado y magic bytes. Devuelve (error o None, nombre_sanitizado).
    """
    if len(content) > MAX_FILE_SIZE:
        return "El comprobante no puede superar 10 MB.", sanitize_filename(filename_raw)
    if len(content) < 4:
        return "El archivo está vacío o no es válido.", sanitize_filename(filename_raw)
    ctype = mime_efectivo_con_firma_archivo(content, content_type or "", filename_raw)
    if "excel" in ctype or "spreadsheet" in ctype or "xls" in ctype:
        msg = (
            "El comprobante debe ser PDF o imagen (JPEG, PNG, HEIC, WebP). No se permiten archivos Excel."
            if mensaje_excel_largo
            else "El comprobante debe ser PDF o imagen (JPEG, PNG, HEIC, WebP)."
        )
        return msg, sanitize_filename(filename_raw)
    if ctype not in ALLOWED_COMPROBANTE_TYPES:
        return (
            "Solo se permiten PDF, imagen (JPEG, PNG, HEIC, WebP) o Word (.docx con foto del recibo).",
            sanitize_filename(filename_raw),
        )
    if not validate_file_magic(content, ctype):
        return "El archivo no corresponde a una imagen, PDF o Word válido.", sanitize_filename(filename_raw)
    return None, sanitize_filename(filename_raw)


def preparar_adjunto_comprobante_para_vision(
    content: bytes,
    content_type: str,
    filename_raw: str,
    *,
    mensaje_excel_largo: bool,
) -> Tuple[Optional[str], bytes, str, str]:
    """
    Valida el adjunto y, si es Word (.docx), extrae la imagen embebida para Gemini/BD.

    Returns:
        (error o None, bytes_listos, nombre_archivo, content_type_efectivo)
    """
    err, filename = validar_adjunto_comprobante_bytes(
        content,
        content_type,
        filename_raw,
        mensaje_excel_largo=mensaje_excel_largo,
    )
    if err:
        return err, content, sanitize_filename(filename_raw), content_type

    ctype = mime_efectivo_comprobante_web(content_type or "", filename_raw)
    from app.services.cobros.comprobante_docx import es_mime_word, extraer_imagen_comprobante_desde_docx

    if not es_mime_word(ctype, filename_raw):
        return None, content, filename, ctype

    try:
        img_bytes, img_fn, img_mime = extraer_imagen_comprobante_desde_docx(content)
    except ValueError as exc:
        return str(exc), content, filename, ctype

    err_img, img_fn_ok = validar_adjunto_comprobante_bytes(
        img_bytes,
        img_mime,
        img_fn,
        mensaje_excel_largo=mensaje_excel_largo,
    )
    if err_img:
        return (
            "La imagen dentro del Word no es válida para escaneo. Suba JPG, PNG o PDF.",
            content,
            filename,
            ctype,
        )
    stem = os.path.splitext(filename)[0] or "comprobante"
    out_fn = sanitize_filename(f"{stem}_{img_fn_ok}")
    return None, img_bytes, out_fn, img_mime


@dataclass(frozen=True)
class MonedaObservacionNormalizados:
    moneda_upper: str
    moneda_guardar: str
    observacion: Optional[str]


@dataclass(frozen=True)
class AutoImportResultado:
    pago_id: Optional[int] = None
    ya_existia_en_pagos: bool = False
    error: Optional[str] = None
    lookup_ms: float = 0.0
    importar_pago_ms: float = 0.0
    cascada_ms: float = 0.0
    commit_ms: float = 0.0
    total_ms: float = 0.0


def normalizar_y_validar_campos_formulario(
    *,
    tipo_cedula: str,
    numero_cedula: str,
    institucion_financiera: str,
    numero_operacion: str,
    monto: float,
    moneda: str,
    observacion: Optional[str],
) -> Tuple[Optional[str], MonedaObservacionNormalizados]:
    """
    Longitudes, moneda permitida y normalización BS/USD. Misma semántica que los endpoints.
    """
    if len(tipo_cedula.strip()) > 2 or len(numero_cedula.strip()) > 13:
        return "Datos inválidos.", MonedaObservacionNormalizados("BS", "BS", None)
    from app.services.institucion_bancaria_requerida import error_si_falta_institucion
    err_inst = error_si_falta_institucion(institucion_financiera)
    if err_inst:
        return err_inst, MonedaObservacionNormalizados("BS", "BS", None)
    if len(institucion_financiera.strip()) > 100 or len(numero_operacion.strip()) > 100:
        return "Datos inválidos.", MonedaObservacionNormalizados("BS", "BS", None)
    obs = observacion
    if obs and len(obs) > 300:
        obs = obs[:300]
    if (moneda or "BS").strip().upper() not in ("BS", "USD", "USDT"):
        return "Moneda no válida.", MonedaObservacionNormalizados("BS", "BS", obs)
    moneda_upper = (moneda or "BS").strip().upper()
    moneda_guardar = "USD" if moneda_upper in ("USD", "USDT") else moneda_upper
    return None, MonedaObservacionNormalizados(
        moneda_upper=moneda_upper,
        moneda_guardar=moneda_guardar[:10],
        observacion=obs,
    )


def resolver_fuente_tasa_reporte_publico(
    db: Session,
    *,
    cedula_lookup: str,
    moneda_upper: str,
    fuente_tasa_cambio: Optional[str] = None,
) -> Optional[str]:
    """Bs.: solo la tasa de cedulas_reportar_bs; el cliente no elige fuente."""
    if (moneda_upper or "").upper() == "BS":
        return fuente_tasa_bs_efectiva_para_cedula(db, cedula_lookup)
    return normalizar_fuente_tasa(fuente_tasa_cambio)


def validar_reglas_bs_tasa_monto_fecha(
    db: Session,
    *,
    cedula_lookup: str,
    fecha_pago: date,
    monto: float,
    mon: MonedaObservacionNormalizados,
    fuente_tasa_cambio: Optional[str] = None,
) -> Optional[str]:
    """Reglas que requieren BD o fecha de hoy (Caracas)."""
    if mon.moneda_upper == "BS":
        if not cedula_autorizada_para_bs(db, cedula_lookup):
            return ERROR_BS_NO_AUTORIZADO
        fuente = resolver_fuente_tasa_reporte_publico(
            db,
            cedula_lookup=cedula_lookup,
            moneda_upper=mon.moneda_upper,
            fuente_tasa_cambio=fuente_tasa_cambio,
        )
        if not fuente:
            return (
                "No hay tasa de cambio configurada para esta cédula en bolívares. "
                "Contacte al administrador."
            )
        row = obtener_tasa_por_fecha(db, fecha_pago)
        if row is None:
            return ERROR_TASA_BS_NO_REGISTRADA.format(fp=fecha_pago.strftime("%d/%m/%Y"))
        t_val = valor_tasa_para_fuente(row, fuente)
        if t_val is None or not float(t_val) > 0:
            fp = fecha_pago.strftime("%d/%m/%Y")
            return mensaje_sin_tasa_para_fuente(fuente, fp)
    err_monto = validar_monto_reporte_publico(monto, mon.moneda_upper)
    if err_monto:
        return err_monto
    if fecha_pago > fecha_hoy_caracas():
        return "La fecha de pago no puede ser futura."
    return None


def nombres_y_apellidos_desde_cliente_nombres(nombres_cliente: str) -> Tuple[str, str]:
    """Parte `clientes.nombres` en nombres + apellidos como en el alta del reporte."""
    nombres = (nombres_cliente or "").strip()
    apellidos = ""
    if " " in nombres:
        parts = nombres.split(None, 1)
        nombres = parts[0]
        apellidos = parts[1] if len(parts) > 1 else ""
    return nombres, apellidos


def crear_pago_reportado_con_referencia_o_retry(
    db: Session,
    *,
    content: bytes,
    ctype: str,
    filename: str,
    cliente_nombres: str,
    tipo_cedula: str,
    numero_cedula: str,
    fecha_pago: date,
    institucion_financiera: str,
    numero_operacion: str,
    monto: float,
    moneda_guardar: str,
    observacion: Optional[str],
    correo_enviado_a: str,
    canal_ingreso: str,
    log_tag_duplicate: str,
    fuente_tasa_cambio: Optional[str] = None,
    comprobante_imagen_id_existente: Optional[str] = None,
    bloquear_si_serial_en_proceso: bool = True,
) -> Tuple[Optional[PagoReportado], Optional[str], Optional[str]]:
    """
    Intenta hasta 4 veces ante colisión de referencia_interna.

    ``bloquear_si_serial_en_proceso``: si False (p. ej. lote Drive), no rechaza el
    alta cuando el mismo serial ya está pendiente/en_revisión (sigue la ventana
    anti-doble-click de minutos).

    Returns:
        (pr, referencia, error) — si error, pr y referencia son None.
    """
    from app.models.pago_comprobante_imagen import PagoComprobanteImagen
    from app.services.pagos_gmail.comprobante_bd import persistir_comprobante_gmail_en_bd

    pr: Optional[PagoReportado] = None
    referencia: Optional[str] = None
    fecha_pago, nota_fecha = resolver_fecha_pago_si_marcador_tecnico(
        fecha_pago,
        numero_operacion=numero_operacion or "",
        observacion=observacion,
    )
    if nota_fecha:
        prev_obs = (observacion or "").strip()
        observacion = f"{prev_obs} {nota_fecha}".strip() if prev_obs else nota_fecha
    numero_operacion_limpio = sanitizar_numero_operacion_comprobante(
        numero_operacion,
        institucion=institucion_financiera,
    )
    num_key = clave_numero_operacion_canonico(
        numero_operacion_limpio,
        institucion=institucion_financiera,
    )
    now_local = datetime.now()
    ventana_desde = now_local - timedelta(minutes=DUPLICADO_NUMERO_OP_VENTANA_MIN)

    def _eliminar_duplicados_rapidos_conservar_primero() -> Tuple[Optional[int], Optional[str], int]:
        """
        Ventana anti-doble-click: mismo numero_operacion en pocos minutos.
        Conserva el primer reporte (created_at/id) y elimina hermanos nuevos en estados no terminales.

        Solo considera filas en estados activos previos a cartera (`_ESTADOS_VENTANA_DUPLICADO_NUM_OP`).
        No usa `eliminado_duplicado`, `rechazado` ni `importado` para bloquear: evita "duplicado fantasma"
        y permite reenvío tras rechazo o tras borrar el pago importado (reemplazo de cartera).
        """
        from app.services.pagos_gmail.parse_campos_comprobante import (
            numeros_operacion_coinciden_o_evasion,
            seriales_banco_ambiguos_para_revision,
        )

        if not num_key:
            return None, None, 0
        rows = db.execute(
            select(
                PagoReportado.id,
                PagoReportado.referencia_interna,
                PagoReportado.estado,
                PagoReportado.numero_operacion,
                PagoReportado.monto,
                PagoReportado.created_at,
            )
            .where(
                PagoReportado.created_at >= ventana_desde,
                PagoReportado.estado.in_(_ESTADOS_VENTANA_DUPLICADO_NUM_OP),
            )
            .order_by(PagoReportado.created_at.asc(), PagoReportado.id.asc())
        ).all()
        same: list[tuple[int, str, str]] = []
        ambiguos_ids: list[int] = []
        for rid, rref, rstate, rop, rmonto, _rc in rows:
            k = clave_numero_operacion_canonico(rop)
            if k == num_key:
                same.append((int(rid), str(rref or ""), str(rstate or "")))
                continue
            if numeros_operacion_coinciden_o_evasion(
                numero_operacion_limpio,
                rop,
                monto_a=monto,
                monto_b=rmonto,
            ):
                same.append((int(rid), str(rref or ""), str(rstate or "")))
                continue
            if seriales_banco_ambiguos_para_revision(numero_operacion_limpio, rop):
                ambiguos_ids.append(int(rid))
        if ambiguos_ids:
            db.execute(
                update(PagoReportado)
                .where(PagoReportado.id.in_(ambiguos_ids))
                .values(
                    estado="en_revision",
                    falla_validadores_manual=True,
                    motivo_rechazo=(
                        "Serial de comprobante similar (1 dígito o truncado) a otro reporte "
                        "en la misma ventana: no se asume el mismo voucher. Revisión manual."
                    )[:2000],
                )
            )
        if not same:
            return None, None, 0
        keep_id, keep_ref, _keep_state = same[0]
        to_mark = [rid for rid, _rref, st in same[1:] if st in ("pendiente", "en_revision", "rechazado")]
        if to_mark:
            # Excepción confirmada: Mercantil no se auto-elimina; pasa a revisión manual.
            if _es_banco_mercantil(institucion_financiera):
                db.execute(
                    update(PagoReportado)
                    .where(PagoReportado.id.in_(to_mark))
                    .values(
                        estado="en_revision",
                        falla_validadores_manual=True,
                        motivo_rechazo=(
                            "Duplicado por número de operación en banco Mercantil: "
                            "excepción activa, requiere revisión manual."
                        )[:2000],
                    )
                )
                return keep_id, keep_ref, 0
            db.execute(
                update(PagoReportado)
                .where(PagoReportado.id.in_(to_mark))
                .values(
                    estado="eliminado_duplicado",
                    falla_validadores_manual=False,
                    motivo_rechazo=(
                        "Eliminado automáticamente por duplicado de número de operación "
                        f"(mismo número que reporte {keep_ref or keep_id})."
                    )[:2000],
                )
            )
        return keep_id, keep_ref, len(to_mark)
    # Colisiones RPC-…-00001 bajo concurrencia: el bloqueo debe ser fiable; nunca continuar sin lock en PostgreSQL.
    for attempt in range(4):
        try:
            bind = db.get_bind()
            if bind.dialect.name == "postgresql":
                hoy_int = int(fecha_hoy_caracas().strftime("%Y%m%d"))
                db.execute(
                    text("SELECT pg_advisory_xact_lock(887766551, :k)"),
                    {"k": hoy_int},
                )
                if num_key:
                    db.execute(
                        text("SELECT pg_advisory_xact_lock(887766554, hashtext(:k))"),
                        {"k": num_key},
                    )
            keep_id, keep_ref, removed = _eliminar_duplicados_rapidos_conservar_primero()
            if keep_id is not None:
                if removed > 0:
                    logger.info(
                        "[%s] numero_operacion duplicado=%s: eliminados %s reportes rápidos; se conserva id=%s ref=%s",
                        log_tag_duplicate,
                        num_key,
                        removed,
                        keep_id,
                        keep_ref,
                    )
                from app.services.cobros.pago_reportado_documento import (
                    mensaje_pago_en_proceso_admin,
                )

                return (
                    None,
                    None,
                    mensaje_pago_en_proceso_admin(keep_ref),
                )

            # Fuera de la ventana: cola activa bloquea (salvo lote Drive).
            if bloquear_si_serial_en_proceso:
                from app.services.cobros.pago_reportado_documento import (
                    mensaje_pago_en_proceso_admin,
                    primer_reportado_en_proceso_mismo_serial,
                )

                hit_cola = primer_reportado_en_proceso_mismo_serial(
                    db, numero_operacion_limpio
                )
                if hit_cola is not None:
                    _hid, href, _hst = hit_cola
                    logger.info(
                        "[%s] numero_operacion=%s ya en proceso reportado_id=%s ref=%s; no se duplica",
                        log_tag_duplicate,
                        num_key,
                        _hid,
                        href,
                    )
                    return (
                        None,
                        None,
                        mensaje_pago_en_proceso_admin(href),
                    )

            # A document number already in the portfolio must not block the customer.
            # Keep the report for manual review; approval/import safeguards still
            # prevent applying the same payment twice.
            referencia = generar_referencia_interna(db)
            nombres, apellidos = nombres_y_apellidos_desde_cliente_nombres(cliente_nombres)
            img_ex = (comprobante_imagen_id_existente or "").strip()
            if img_ex:
                hit = db.execute(
                    select(PagoComprobanteImagen.id).where(PagoComprobanteImagen.id == img_ex)
                ).scalars().first()
                if not hit:
                    return (
                        None,
                        None,
                        "El comprobante asociado al borrador ya no está disponible. Vuelva a escanear.",
                    )
                img_id = str(hit)
            else:
                stored = persistir_comprobante_gmail_en_bd(db, content, ctype)
                if not stored:
                    return (
                        None,
                        None,
                        "No se pudo almacenar el comprobante. Use PDF o imagen JPEG, PNG, HEIC o WebP válida.",
                    )
                img_id, _url = stored
            cedula_lookup = (
                f"{(tipo_cedula or '').strip().upper()}{(numero_cedula or '').strip()}"
                .replace("-", "")
                .replace(" ", "")
            )
            moneda_upper = (moneda_guardar or "").strip().upper()
            if moneda_upper == "BS":
                fuente_guardar = resolver_fuente_tasa_reporte_publico(
                    db,
                    cedula_lookup=cedula_lookup,
                    moneda_upper="BS",
                )
                if not fuente_guardar:
                    return (
                        None,
                        None,
                        "No hay tasa de cambio configurada para esta cédula en bolívares.",
                    )
            else:
                fuente_guardar = normalizar_fuente_tasa(fuente_tasa_cambio)
            # RapiCredit es beneficiario, no banco: rechazar y recuperar por serial/notas.
            from app.services.pagos_gmail.gemini_service import (
                _es_beneficiario_rapicredit_como_banco,
                _resolver_institucion_escaner,
            )
            inst_guardar = (institucion_financiera or "").strip()
            if _es_beneficiario_rapicredit_como_banco(inst_guardar):
                recovered = _resolver_institucion_escaner(
                    inst_guardar,
                    notas=observacion or "",
                    numero_operacion=numero_operacion_limpio or numero_operacion,
                )
                logger.info(
                    "[%s] institucion RAPICREDIT rechazada; recuperada=%r op=%s",
                    log_tag_duplicate,
                    recovered,
                    (numero_operacion_limpio or "")[:40],
                )
                if not (recovered or "").strip():
                    return (
                        None,
                        None,
                        "OCR detectó RapiCredit (beneficiario, no banco). "
                        "Indique la institución emisora (Mercantil, BNC, Binance, Recibo, etc.).",
                    )
                inst_guardar = recovered
            if not (inst_guardar or "").strip():
                return (
                    None,
                    None,
                    "Institución financiera vacía. Indique el banco emisor del comprobante.",
                )
            pr = PagoReportado(
                referencia_interna=referencia,
                nombres=nombres,
                apellidos=apellidos,
                tipo_cedula=tipo_cedula.strip().upper(),
                numero_cedula=numero_cedula.strip(),
                fecha_pago=fecha_pago,
                institucion_financiera=inst_guardar[:100],
                numero_operacion=numero_operacion_limpio[:100],
                monto=monto,
                moneda=moneda_guardar[:10],
                comprobante_imagen_id=img_id,
                comprobante_nombre=filename[:255],
                ruta_comprobante=None,
                observacion=observacion[:300] if observacion else None,
                correo_enviado_a=correo_enviado_a,
                estado="pendiente",
                canal_ingreso=canal_ingreso,
                fuente_tasa_cambio=fuente_guardar,
            )
            db.add(pr)
            db.commit()
            db.refresh(pr)
            return pr, referencia, None
        except ProgrammingError as pe:
            db.rollback()
            err_msg = str(pe.orig) if getattr(pe, "orig", None) else str(pe)
            if "fuente_tasa_cambio" in err_msg:
                logger.error(
                    "[%s] Columna pagos_reportados.fuente_tasa_cambio ausente (ejecutar migracion 077)",
                    log_tag_duplicate,
                )
                return (
                    None,
                    None,
                    "El servicio requiere actualizar la base de datos. Intente en unos minutos o contacte por WhatsApp 424-4579934.",
                )
            raise
        except IntegrityError as ie:
            db.rollback()
            err_msg = str(ie.orig) if getattr(ie, "orig", None) else str(ie)
            if "referencia_interna" in err_msg and attempt < 3:
                logger.warning(
                    "[%s] Duplicate referencia_interna, reintentando (intento %s): %s",
                    log_tag_duplicate,
                    attempt + 1,
                    ie,
                )
                continue
            dup_msg = (
                "Ya existe un reporte con esa referencia. Si enviaste el formulario dos veces, no hace falta volver a enviar. Si no, intenta de nuevo en un momento."
                if log_tag_duplicate == "COBROS_PUBLIC"
                else "Ya existe un reporte con esa referencia. Intente de nuevo en un momento."
            )
            return None, None, dup_msg
    return None, None, "Ya existe un reporte con esa referencia. Intente de nuevo en un momento."


def token_bearer_o_query(request, token_query: Optional[str] = None) -> Optional[str]:
    """Solo Authorization: Bearer. El token en query queda fuera para no dejarlo en historial ni logs."""
    del token_query
    auth_header = (request.headers.get("Authorization", "") if request is not None else "") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip() or None
    return None
