"""
Reportes por cédula.
"""
import io
from datetime import date, datetime
from typing import List
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.cliente import Cliente
from app.models.cuota import Cuota
from app.models.modelo_vehiculo import ModeloVehiculo
from app.models.pago import Pago
from app.models.prestamo import Prestamo
from app.services.cuota_estado import TZ_NEGOCIO, hoy_negocio

from app.api.v1.endpoints.reportes_utils import _safe_float

router = APIRouter(dependencies=[Depends(get_current_user)])

_HEADERS_NO_CACHE = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
}


def _expr_saldo_cuota():
    """Lo que falta pagar de la cuota (monto − total_pagado, mínimo 0)."""
    return func.greatest(Cuota.monto - func.coalesce(Cuota.total_pagado, 0), 0)


def _expr_pago_operativo():
    """Misma exclusión que reportes de cartera: sin ANULADO* ni DUPLICADO."""
    estado_pago = func.upper(func.trim(func.coalesce(Pago.estado, "")))
    return and_(
        ~estado_pago.like("ANULADO%"),
        estado_pago.is_distinct_from("DUPLICADO"),
    )


def _fecha_pago_iso(val) -> str:
    """Fecha de pago (datetime/date) → YYYY-MM-DD; vacío si no hay valor."""
    if val is None:
        return ""
    if hasattr(val, "date") and not isinstance(val, date):
        try:
            val = val.date()
        except Exception:
            pass
    if isinstance(val, datetime):
        val = val.date()
    if isinstance(val, date):
        return val.isoformat()
    s = str(val).strip()
    return s[:10] if s else ""


def _fecha_culminacion_o_vigente(fecha_ultima_cuota_pagada) -> str:
    """
    Si la última cuota del plan ya está pagada → su ``fecha_pago``.
    Si no (crédito vigente) → literal ``VIGENTE``.
    """
    iso = _fecha_pago_iso(fecha_ultima_cuota_pagada)
    return iso if iso else "VIGENTE"


@router.get("/por-cedula")
def get_reportes_por_cedula(db: Session = Depends(get_db)):
    """
    Reporte por cédula (datos vivos de BD, sin caché):
    id préstamo, cédula, nombre, email (clientes.email), teléfono
    (``clientes.telefono``), modelo de moto (texto ``prestamos.modelo_vehiculo``
    o, si falta, nombre en catálogo ``modelos_vehiculos`` por
    ``prestamos.modelo_vehiculo_id``),
    total financiamiento, total abono (pagos operativos), cuotas totales,
    cuotas pagadas, cuotas atrasadas (vencidas con saldo), monto atrasado
    (saldo pendiente de esas cuotas: un abono parcial lo reduce), fecha de
    aprobación (``prestamos.fecha_aprobacion``) y fecha de culminación
    (``cuotas.fecha_pago`` de la última cuota solo si esa cuota ya está pagada;
    si no ha terminado de pagar el 100%, el literal ``VIGENTE``).
    """
    prestamos = (
        db.execute(
            select(Prestamo)
            .where(Prestamo.estado == "APROBADO")
            .order_by(Prestamo.id)
        )
    ).scalars().all()

    ids = [p.id for p in prestamos]
    abono_map: dict = {}
    pagadas_map: dict = {}
    atrasadas_map: dict = {}
    monto_atrasadas_map: dict = {}
    culminacion_map: dict = {}
    hoy = hoy_negocio()

    if ids:
        rows_abono = db.execute(
            select(Pago.prestamo_id, func.coalesce(func.sum(Pago.monto_pagado), 0))
            .where(
                Pago.prestamo_id.in_(ids),
                _expr_pago_operativo(),
            )
            .group_by(Pago.prestamo_id)
        ).fetchall()
        abono_map = {r[0]: _safe_float(r[1]) for r in rows_abono}

        # Culminación = fecha_pago de la última cuota SOLO si está 100% pagada.
        # Sin pago / pago parcial / última cuota impaga → no entra al map → "VIGENTE".
        ultima_num = (
            select(
                Cuota.prestamo_id.label("prestamo_id"),
                func.max(Cuota.numero_cuota).label("n"),
            )
            .where(Cuota.prestamo_id.in_(ids))
            .group_by(Cuota.prestamo_id)
        ).subquery()
        rows_culm = db.execute(
            select(Cuota.prestamo_id, Cuota.fecha_pago)
            .join(
                ultima_num,
                and_(
                    Cuota.prestamo_id == ultima_num.c.prestamo_id,
                    Cuota.numero_cuota == ultima_num.c.n,
                ),
            )
            .where(
                Cuota.estado.in_(["PAGADO", "PAGO_ADELANTADO"]),
                Cuota.fecha_pago.isnot(None),
            )
        ).fetchall()
        culminacion_map = {r[0]: r[1] for r in rows_culm}

        rows_pagadas = db.execute(
            select(Cuota.prestamo_id, func.count())
            .where(
                Cuota.prestamo_id.in_(ids),
                Cuota.estado.in_(["PAGADO", "PAGO_ADELANTADO"]),
            )
            .group_by(Cuota.prestamo_id)
        ).fetchall()
        pagadas_map = {r[0]: int(r[1]) for r in rows_pagadas}

        # Atrasadas = vencidas e impagas (no futuras PENDIENTE). Así el Excel refleja pagos.
        filtro_atrasadas = and_(
            Cuota.prestamo_id.in_(ids),
            ~Cuota.estado.in_(["PAGADO", "PAGO_ADELANTADO", "CANCELADA"]),
            Cuota.fecha_vencimiento.isnot(None),
            Cuota.fecha_vencimiento <= hoy,
        )
        rows_atrasadas = db.execute(
            select(Cuota.prestamo_id, func.count())
            .where(filtro_atrasadas)
            .group_by(Cuota.prestamo_id)
        ).fetchall()
        atrasadas_map = {r[0]: int(r[1]) for r in rows_atrasadas}

        rows_monto_atrasadas = db.execute(
            select(Cuota.prestamo_id, func.coalesce(func.sum(_expr_saldo_cuota()), 0))
            .where(filtro_atrasadas)
            .group_by(Cuota.prestamo_id)
        ).fetchall()
        monto_atrasadas_map = {r[0]: _safe_float(r[1]) for r in rows_monto_atrasadas}

    # Cliente en lote (evita N+1): cédula, nombre, email y teléfono.
    cliente_ids = sorted(
        {int(p.cliente_id) for p in prestamos if getattr(p, "cliente_id", None)}
    )
    cli_map: dict[int, tuple[str, str, str, str]] = {}
    if cliente_ids:
        for cid, ced, nom, eml, tel in db.execute(
            select(
                Cliente.id,
                Cliente.cedula,
                Cliente.nombres,
                Cliente.email,
                Cliente.telefono,
            ).where(Cliente.id.in_(cliente_ids))
        ).all():
            cli_map[int(cid)] = (
                ced or "",
                nom or "",
                (eml or "").strip(),
                (tel or "").strip(),
            )

    # Modelo: texto en préstamo; si vacío, catálogo por modelo_vehiculo_id.
    modelo_ids = sorted(
        {
            int(mid)
            for mid in (
                getattr(p, "modelo_vehiculo_id", None) for p in prestamos
            )
            if mid is not None
        }
    )
    modelo_catalogo_map: dict[int, str] = {}
    if modelo_ids:
        for mid, nombre_mod in db.execute(
            select(ModeloVehiculo.id, ModeloVehiculo.modelo).where(
                ModeloVehiculo.id.in_(modelo_ids)
            )
        ).all():
            modelo_catalogo_map[int(mid)] = str(nombre_mod or "").strip()

    items: List[dict] = []
    for p in prestamos:
        cedula = p.cedula or ""
        nombre = p.nombres or ""
        email = ""
        telefono = ""
        if p.cliente_id is not None:
            row_cli = cli_map.get(int(p.cliente_id))
            if row_cli:
                cedula = cedula or row_cli[0]
                nombre = nombre or row_cli[1]
                email = row_cli[2] or ""
                telefono = row_cli[3] or ""
        modelo_texto = str(getattr(p, "modelo_vehiculo", None) or "").strip()
        mid = getattr(p, "modelo_vehiculo_id", None)
        modelo_moto = modelo_texto or (
            modelo_catalogo_map.get(int(mid), "") if mid is not None else ""
        )
        items.append(
            {
                "id_prestamo": p.id,
                "cedula": cedula,
                "nombre": nombre,
                "email": email,
                "telefono": telefono,
                "modelo_moto": modelo_moto,
                "total_financiamiento": round(_safe_float(p.total_financiamiento), 2),
                "total_abono": round(abono_map.get(p.id, 0), 2),
                "cuotas_totales": p.numero_cuotas or 0,
                "cuotas_pagadas": pagadas_map.get(p.id, 0),
                "cuotas_atrasadas": atrasadas_map.get(p.id, 0),
                "monto_cuotas_atrasadas": round(monto_atrasadas_map.get(p.id, 0), 2),
                "fecha_aprobacion": _fecha_pago_iso(
                    getattr(p, "fecha_aprobacion", None)
                ),
                "fecha_culminacion": _fecha_culminacion_o_vigente(
                    culminacion_map.get(p.id)
                ),
            }
        )
    generado = datetime.now(ZoneInfo(TZ_NEGOCIO)).strftime("%Y-%m-%d %H:%M:%S")
    return {"items": items, "generado": generado}


def _generar_excel_por_cedula(items: List[dict], generado: str = "") -> bytes:
    """Genera Excel reporte por cédula."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    hoy = date.today()
    meses_es = {
        1: "Enero",
        2: "Febrero",
        3: "Marzo",
        4: "Abril",
        5: "Mayo",
        6: "Junio",
        7: "Julio",
        8: "Agosto",
        9: "Septiembre",
        10: "Octubre",
        11: "Noviembre",
        12: "Diciembre",
    }
    mes_es = meses_es.get(hoy.month, "")
    ano = hoy.year
    titulo_pestana = f"Por cédula - {mes_es} {ano}"
    ws.title = titulo_pestana
    ws.append(["Reporte por cédula"])
    ws.append([f"Generado: {generado} (hora Caracas, datos en vivo de la BD)" if generado else ""])
    total_financiamiento = sum(r.get("total_financiamiento", 0) for r in items)
    total_abono = sum(r.get("total_abono", 0) for r in items)
    total_atrasos = sum(r.get("monto_cuotas_atrasadas", 0) for r in items)
    ws.append(
        [
            f"Total financiamiento: ${total_financiamiento:.2f} | "
            f"Total abono: ${total_abono:.2f} | "
            f"Total atrasos: ${total_atrasos:.2f}"
        ]
    )
    ws.append([])
    ws.append(
        [
            "ID Préstamo",
            "Cédula",
            "Nombre",
            "Email",
            "Teléfono",
            "Modelo de moto",
            "Total financiamiento ($)",
            "Total abono ($)",
            "Cuotas totales",
            "Cuotas pagadas",
            "Cuotas atrasadas",
            "Saldo atrasado ($)",
            "Fecha de aprobación",
            "Fecha de culminación",
        ]
    )
    for r in items:
        ws.append(
            [
                str(r.get("id_prestamo", "")),
                r.get("cedula", ""),
                r.get("nombre", ""),
                r.get("email", ""),
                r.get("telefono", ""),
                r.get("modelo_moto", ""),
                r.get("total_financiamiento", 0),
                r.get("total_abono", 0),
                r.get("cuotas_totales", 0),
                r.get("cuotas_pagadas", 0),
                r.get("cuotas_atrasadas", 0),
                r.get("monto_cuotas_atrasadas", 0),
                r.get("fecha_aprobacion", ""),
                r.get("fecha_culminacion", ""),
            ]
        )
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.post("/sync-contacto-hoja-mora")
def sync_contacto_hoja_mora(
    db: Session = Depends(get_db),
    sheet_id: str | None = None,
    dry_run: bool = False,
):
    """
    Rellena Email y Teléfono (cols E–F) en hoja Drive de mora según clientes.
    Compartir la hoja con la cuenta de servicio Google (Editor).
    """
    from fastapi import HTTPException

    from app.services.hoja_mora_contacto_sync import (
        DEFAULT_SHEET_ID,
        sincronizar_contacto_hoja_mora,
    )

    sid = (sheet_id or DEFAULT_SHEET_ID).strip()
    try:
        stats = sincronizar_contacto_hoja_mora(
            db, spreadsheet_id=sid, dry_run=dry_run
        )
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return stats


@router.get("/exportar/cedulas-cuota-hoja")
def exportar_cedulas_cuota_hoja(db: Session = Depends(get_db)):
    """Excel Cédula | Cuota | mora y saldo vencido (1 jun 2026 y hoy)."""
    from fastapi import HTTPException

    from app.services.reporte_cedulas_cuota_hoja import (
        construir_excel_cedulas_cuota_hoja,
    )

    try:
        content, n_filas, n_con_cuota = construir_excel_cedulas_cuota_hoja(db)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    hoy_str = date.today().isoformat()
    filename = f"cedulas_cuota_hoja_{hoy_str}.xlsx"
    headers = {
        "Content-Disposition": f"attachment; filename={filename}",
        "X-Filas": str(n_filas),
        "X-Filas-Con-Cuota": str(n_con_cuota),
        "Access-Control-Expose-Headers": "X-Filas, X-Filas-Con-Cuota, Content-Disposition",
        **_HEADERS_NO_CACHE,
    }
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


@router.get("/exportar/cedula")
def exportar_cedula(db: Session = Depends(get_db)):
    """Exporta reporte por cédula en Excel (siempre recalculado desde BD)."""
    data = get_reportes_por_cedula(db=db)
    items = data.get("items", [])
    content = _generar_excel_por_cedula(items, data.get("generado", ""))
    hoy_str = date.today().isoformat()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=reporte_por_cedula_{hoy_str}.xlsx",
            **_HEADERS_NO_CACHE,
        },
    )
