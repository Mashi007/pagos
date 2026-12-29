"""
Aprobación automática de pagos reportados Binance.

Todo pago Binance se aprueba automáticamente salvo:
- serial duplicado (cartera, pagos con error u otro reporte activo),
- monto superior a 400 en cualquier moneda (sin convertir).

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
    monto_requiere_revision_manual,
    nota_umbral_revision_manual,
)

OBS_BINANCE_SIN_SERIAL = "BINANCE sin Id. de orden: revisión manual"
OBS_BINANCE_SERIAL_DUPLICADO = "DUPLICADO: serial Binance ya registrado"


def es_reportado_binance(pr: Any) -> bool:
    return es_institucion_binance(getattr(pr, "institucion_financiera", None))


def binance_tiene_serial_utilizable(pr: Any) -> bool:
    if not reportado_tiene_serial_banco(pr):
        return False
    serial = digitos_serial_binance(getattr(pr, "numero_operacion", None))
    return any(ch.isdigit() for ch in serial)


def motivos_revision_manual_binance_contenido(pr: Any) -> List[str]:
    """Motivos visibles en el propio reporte (serial ausente o monto alto)."""
    motivos: List[str] = []
    inst = getattr(pr, "institucion_financiera", None)
    if monto_requiere_revision_manual(
        getattr(pr, "monto", None),
        moneda=getattr(pr, "moneda", None),
        institucion=inst,
    ):
        motivos.append(nota_umbral_revision_manual(inst))
    if not binance_tiene_serial_utilizable(pr):
        motivos.append(OBS_BINANCE_SIN_SERIAL)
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
