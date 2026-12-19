"""
Elimina pagos reportados de la cola (pendiente / en_revision / importado).

Nunca borra filas de `pagos` ni `cuota_pagos`. El historial del reporte
cae por CASCADE. Acción irreversible sobre la fila de `pagos_reportados`.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, defer

from app.models.pago_reportado import PagoReportado
from app.services.institucion_bancaria_requerida import (
    es_marcador_banco_revision_manual,
)

logger = logging.getLogger(__name__)

MAX_ELIMINAR_SELECCIONADOS = 80
ESTADOS_ELIMINABLES_COLA = frozenset({"pendiente", "en_revision", "importado"})
_PURGE_REVISION_MANUAL_LIMIT = 400
_PURGE_REVISION_MANUAL_MAX_BATCHES = 20


def condicion_banco_revision_manual():
    """WHERE: institucion_financiera es el marcador OCR REVISION_MANUAL."""
    inst = func.upper(func.trim(func.coalesce(PagoReportado.institucion_financiera, "")))
    return or_(inst == "REVISION_MANUAL", inst == "REVISION MANUAL")


def purgar_reportados_banco_revision_manual(
    db: Session,
    *,
    limit: int = _PURGE_REVISION_MANUAL_LIMIT,
) -> int:
    """
    Borra de la cola (pendiente / en_revision) reportes cuyo banco es
    REVISION_MANUAL: OCR no leyó el emisor; no requieren revisión humana.
    No toca ``pagos`` de cartera.
    """
    rows = list(
        db.execute(
            select(PagoReportado)
            .options(defer(PagoReportado.recibo_pdf))
            .where(
                PagoReportado.estado.in_(("pendiente", "en_revision")),
                condicion_banco_revision_manual(),
            )
            .order_by(PagoReportado.id.asc())
            .limit(max(1, int(limit)))
        )
        .scalars()
        .all()
    )
    if not isinstance(rows, list) or not rows:
        return 0
    ids: List[int] = []
    estados_previos: Dict[int, str] = {}
    for pr in rows:
        if not es_marcador_banco_revision_manual(
            getattr(pr, "institucion_financiera", None)
        ):
            continue
        pid = int(pr.id)
        ids.append(pid)
        estados_previos[pid] = (pr.estado or "").strip()
        db.delete(pr)
    if not ids:
        return 0
    db.commit()
    logger.info(
        "[COBROS] purga banco REVISION_MANUAL n=%s ids=%s (sin revisión)",
        len(ids),
        ids[:40],
    )
    try:
        from app.api.v1.endpoints.cobros.listado_kpis_cache import (
            _drop_pagos_from_listado_kpis_cache,
            _invalidate_cobros_listado_kpis_cache,
        )

        _drop_pagos_from_listado_kpis_cache(ids, estados_previos=estados_previos)
        _invalidate_cobros_listado_kpis_cache()
    except Exception as e:
        logger.warning("[COBROS] cache tras purga REVISION_MANUAL: %s", e)
    return len(ids)


def purgar_reportados_banco_revision_manual_hasta_vaciar(
    db: Session,
    *,
    limit: int = _PURGE_REVISION_MANUAL_LIMIT,
    max_batches: int = _PURGE_REVISION_MANUAL_MAX_BATCHES,
) -> int:
    """Repite la purga por lotes hasta vaciar la cola o agotar `max_batches`."""
    total = 0
    for _ in range(max(1, int(max_batches))):
        n = purgar_reportados_banco_revision_manual(db, limit=limit)
        total += n
        if n < max(1, int(limit)):
            break
    return total


def eliminar_pagos_reportados_seleccionados(
    db: Session,
    ids: Sequence[int],
) -> Dict[str, Any]:
    """
    Borra hasta MAX_ELIMINAR_SELECCIONADOS reportes de cola.

    Omite ids inexistentes o con estado no eliminable
    (p. ej. aprobado/rechazado: el pago de cartera se conserva).
    `importado` sí se puede quitar de cobros: solo borra el reporte, no `pagos`.
    """
    uniq = sorted({int(x) for x in ids if int(x) > 0})
    if not uniq:
        return {
            "ok": False,
            "eliminados": [],
            "omitidos": [],
            "mensaje": "Debe indicar al menos un pago reportado.",
        }
    if len(uniq) > MAX_ELIMINAR_SELECCIONADOS:
        return {
            "ok": False,
            "eliminados": [],
            "omitidos": [],
            "mensaje": (
                f"Máximo {MAX_ELIMINAR_SELECCIONADOS} reportes por lote."
            ),
        }

    rows = list(
        db.execute(select(PagoReportado).where(PagoReportado.id.in_(uniq)))
        .scalars()
        .all()
    )
    por_id = {int(r.id): r for r in rows}
    eliminados: List[Dict[str, Any]] = []
    omitidos: List[Dict[str, Any]] = []
    estados_previos: Dict[int, str] = {}

    for pid in uniq:
        pr = por_id.get(pid)
        if pr is None:
            omitidos.append({"id": pid, "motivo": "no_encontrado"})
            continue
        estado = (pr.estado or "").strip()
        if estado not in ESTADOS_ELIMINABLES_COLA:
            omitidos.append(
                {
                    "id": pid,
                    "motivo": "estado_no_eliminable",
                    "estado": estado,
                }
            )
            continue
        ref = (pr.referencia_interna or "").strip() or str(pid)
        estados_previos[pid] = estado
        db.delete(pr)
        eliminados.append({"id": pid, "referencia_interna": ref, "estado": estado})

    if eliminados:
        db.commit()
        logger.info(
            "[COBROS] eliminar-seleccionados n=%s ids=%s (pagos cartera no tocados)",
            len(eliminados),
            [x["id"] for x in eliminados],
        )

    n = len(eliminados)
    if n == 0:
        counts: Dict[str, int] = {}
        for x in omitidos:
            key = str(x.get("estado") or x.get("motivo") or "otro").strip() or "otro"
            counts[key] = counts.get(key, 0) + 1
        extra = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        mensaje = "Ningún reporte de la cola se pudo eliminar."
        if extra:
            mensaje = (
                f"{mensaje} Omitidos ({extra}). "
                "Los pagos en cartera no se modifican."
            )
    elif n == 1:
        mensaje = (
            f"Pago reportado {eliminados[0]['referencia_interna']} eliminado. "
            "Los pagos en cartera no se modificaron."
        )
    else:
        mensaje = (
            f"{n} pagos reportados eliminados. "
            "Los pagos en cartera no se modificaron."
        )
    return {
        "ok": n > 0,
        "eliminados": eliminados,
        "omitidos": omitidos,
        "estados_previos": estados_previos,
        "mensaje": mensaje,
    }
