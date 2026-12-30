"""
Aprobación automática de pagos reportados Binance.

Todo pago Binance se aprueba automáticamente salvo:
- serial duplicado (cartera, pagos con error u otro reporte activo),
- monto superior a 400 en cualquier moneda (sin convertir),
- moneda BS (Binance Pay es USD/USDT; importar como bolívares convertiría el monto).

Sin un serial utilizable no se puede descartar un duplicado, así que también
queda en revisión manual.
"""
from __future__ import annotations

from typing import Any, List

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.documento import normalize_documento
from app.models.pago import Pago
from app.models.pago_con_error import PagoConError

from app.services.cobros.pago_reportado_documento import (
    primer_reportado_en_proceso_mismo_serial,
    reportado_tiene_serial_banco,
)
from app.services.pago_binance_serial_unico import (
    digitos_serial_binance,
    es_institucion_binance,
    primer_pago_id_mismo_serial_binance,
)
from app.services.pago_numero_documento import (
    _condiciones_pago_serial_vigente,
    documento_colisiona_evasion_registrado,
)
from app.services.pagos_gmail.parse_campos_comprobante import (
    NOTA_UMBRAL_REVISION_MANUAL,
    monto_requiere_revision_manual,
)

OBS_BINANCE_SIN_SERIAL = "BINANCE sin Id. de orden: revisión manual"
OBS_BINANCE_SERIAL_DUPLICADO = "DUPLICADO: serial Binance ya registrado"
OBS_BINANCE_MONEDA_BS = "BINANCE en bolívares: revisión manual"


def es_reportado_binance(pr: Any) -> bool:
    return es_institucion_binance(getattr(pr, "institucion_financiera", None))


def binance_tiene_serial_utilizable(pr: Any) -> bool:
    if not reportado_tiene_serial_banco(pr):
        return False
    serial = digitos_serial_binance(getattr(pr, "numero_operacion", None))
    return any(ch.isdigit() for ch in serial)


def binance_moneda_es_bolivares(pr: Any) -> bool:
    """Binance Pay se liquida en USD/USDT. Un reporte en BS convertiría el monto al importar."""
    mon = (getattr(pr, "moneda", None) or "").strip().upper()
    return mon == "BS"


def motivos_revision_manual_binance_contenido(pr: Any) -> List[str]:
    """Motivos visibles en el propio reporte (serial ausente, monto alto o moneda BS)."""
    motivos: List[str] = []
    if monto_requiere_revision_manual(
        getattr(pr, "monto", None),
        moneda=getattr(pr, "moneda", None),
    ):
        motivos.append(NOTA_UMBRAL_REVISION_MANUAL)
    if not binance_tiene_serial_utilizable(pr):
        motivos.append(OBS_BINANCE_SIN_SERIAL)
    if binance_moneda_es_bolivares(pr):
        motivos.append(OBS_BINANCE_MONEDA_BS)
    return motivos


def _serial_exacto_en_pagos(db: Session, op: str) -> bool:
    """Coincidencia exacta en ``pagos`` o ``pagos_con_errores`` (sin mirar reportes)."""
    num = (normalize_documento(op) or "").upper()
    if not num:
        return False
    q = select(Pago.id).where(
        func.upper(Pago.numero_documento) == num,
        _condiciones_pago_serial_vigente(),
    ).limit(1)
    if db.scalar(q) is not None:
        return True
    qe = select(PagoConError.id).where(func.upper(PagoConError.numero_documento) == num).limit(1)
    return db.scalar(qe) is not None


def binance_serial_duplicado(db: Session, pr: Any) -> bool:
    op = (getattr(pr, "numero_operacion", None) or "").strip()
    if not op:
        return False
    if _serial_exacto_en_pagos(db, op):
        return True
    if documento_colisiona_evasion_registrado(db, op, incluir_reportados_activos=False):
        return True
    if (
        primer_pago_id_mismo_serial_binance(
            db,
            op,
            institucion_bancaria=getattr(pr, "institucion_financiera", None),
        )
        is not None
    ):
        return True
    pid = getattr(pr, "id", None)
    otro = primer_reportado_en_proceso_mismo_serial(db, op, excluir_id=pid)
    if otro is None:
        return False
    # El primer reporte registrado conserva la aprobación; los posteriores son duplicados.
    return pid is None or int(otro[0]) < int(pid)


def motivos_revision_manual_binance(db: Session, pr: Any) -> List[str]:
    """Lista vacía = el pago Binance se aprueba automáticamente."""
    motivos = motivos_revision_manual_binance_contenido(pr)
    if OBS_BINANCE_SIN_SERIAL not in motivos and binance_serial_duplicado(db, pr):
        motivos.append(OBS_BINANCE_SERIAL_DUPLICADO)
    return motivos


def anotar_motivos_revision_manual_binance(pr: Any, motivos: List[str]) -> None:
    """Deja el motivo en la observación persistida del reporte."""
    obs = (getattr(pr, "observacion", None) or "").strip()
    for m in motivos:
        if m not in obs:
            obs = f"{obs} / {m}" if obs else m
    pr.observacion = obs[:2000] or None


def aprobar_binance_si_corresponde(db: Session, pr: Any, log_tag: str) -> str:
    """
    Aprueba e importa un Binance en pendiente/en_revision si no es duplicado
    y el monto no supera 400. Devuelve el estado final.
    """
    estado = (getattr(pr, "estado", None) or "").strip()
    if not es_reportado_binance(pr) or estado not in ("pendiente", "en_revision"):
        return estado or "skip"
    motivos = motivos_revision_manual_binance(db, pr)
    if motivos:
        anotar_motivos_revision_manual_binance(pr, motivos)
        pr.estado = "en_revision"
        pr.falla_validadores_manual = True
        db.add(pr)
        db.commit()
        return "en_revision"

    from app.services.cobros.cobros_publico_reporte_service import (
        intentar_importar_reportado_automatico,
    )
    from app.services.cobros.saneamiento_aprobado_limbo import (
        asegurar_aprobado_no_queda_en_limbo,
    )

    ref = (getattr(pr, "referencia_interna", None) or "").strip() or str(pr.id)
    pr.estado = "aprobado"
    pr.falla_validadores_manual = False
    db.add(pr)
    db.commit()
    db.refresh(pr)
    intentar_importar_reportado_automatico(db, pr, ref, log_tag)
    asegurar_aprobado_no_queda_en_limbo(db, pr, ref, log_tag)
    try:
        db.refresh(pr)
    except Exception:
        pass
    return (getattr(pr, "estado", None) or "").strip() or "en_revision"


_libera_lock = __import__("threading").Lock()
_libera_last_run = 0.0
_LIBERA_MIN_INTERVAL_SEC = 20.0


def liberar_binance_en_revision_guarded(db: Session, *, max_ids: int = 8) -> int:
    """Una pasada acotada al abrir el listado; no bloquea si otra ya corre."""
    import time

    global _libera_last_run
    now = time.monotonic()
    if now - _libera_last_run < _LIBERA_MIN_INTERVAL_SEC:
        return 0
    if not _libera_lock.acquire(blocking=False):
        return 0
    try:
        _libera_last_run = time.monotonic()
        return liberar_binance_en_revision(
            db,
            max_ids=max_ids,
            deadline_monotonic=time.monotonic() + 4.0,
        )
    finally:
        _libera_lock.release()


def liberar_binance_en_revision(
    db: Session,
    *,
    max_ids: int = 12,
    deadline_monotonic: float | None = None,
) -> int:
    """Reintenta Binance que quedaron en revisión por reglas anteriores."""
    import time

    from app.models.pago_reportado import PagoReportado

    # Mirar más filas que el cupo de importación: los duplicados o montos altos
    # siguen en revisión y no deben tapar a los Binance que sí pueden aprobarse.
    ids = list(
        db.execute(
            select(PagoReportado.id)
            .where(
                PagoReportado.estado.in_(("pendiente", "en_revision")),
                PagoReportado.institucion_financiera.ilike("%binance%"),
            )
            .order_by(PagoReportado.id.desc())
            .limit(max(max_ids * 4, max_ids))
        )
        .scalars()
        .all()
    )
    liberados = 0
    intentos = 0
    for pid in ids:
        if intentos >= max_ids:
            break
        if deadline_monotonic is not None and time.monotonic() > deadline_monotonic:
            break
        try:
            pr = db.get(PagoReportado, int(pid))
            if pr is None:
                continue
            if motivos_revision_manual_binance(db, pr):
                aprobar_binance_si_corresponde(db, pr, "COBROS_BINANCE_LIBERA")
                continue
            intentos += 1
            if aprobar_binance_si_corresponde(db, pr, "COBROS_BINANCE_LIBERA") == "importado":
                liberados += 1
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
    return liberados
