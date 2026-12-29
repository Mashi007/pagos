"""
Altas de clientes desde snapshot Drive (pestaña CONCILIACIÓN, columnas D–G).

Solo administradores. Los datos base provienen de la tabla `drive` (sync existente).
"""
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, require_admin, require_it_master
from app.schemas.auth import UserResponse
from app.schemas.cliente import ClienteDriveImportarFilaBody
from app.services.cliente_alta_desde_drive_service import (
    eliminar_candidato_cliente_pasivo,
    exportar_candidatos_drive_excel_y_borrar_filas,
    importar_fila_desde_drive,
    importar_seleccion_desde_drive,
    listar_auditoria,
    obtener_candidatos_drive_para_api,
    refrescar_cache_candidatos_drive,
)

router = APIRouter(dependencies=[Depends(get_current_user)])


@router.get("/candidatos", summary="Cédulas en Drive no registradas en clientes (admin)")
def get_drive_clientes_candidatos(
    fresh: bool = Query(
        False,
        description="Si true, ignora la caché materializada y recalcula al vuelo (luego persiste caché).",
    ),
    db: Session = Depends(get_db),
    _: UserResponse = Depends(require_admin),
):
    return obtener_candidatos_drive_para_api(db, forzar_calculo=bool(fresh))


@router.post("/refresh-cache", summary="Recalcular y persistir lista candidatos Drive (admin)")
def post_drive_clientes_refresh_cache(
    db: Session = Depends(get_db),
    _: UserResponse = Depends(require_admin),
):
    """Útil manualmente; el job 01:00 Caracas importa seleccionables y refresca caché."""
    return refrescar_cache_candidatos_drive(db)


class EliminarCandidatoClientePasivoBody(BaseModel):
    sheet_row_number: int = Field(..., ge=1, le=1_000_000)
    cedula_cmp: Optional[str] = Field(
        None,
        max_length=32,
        description="Cédula normalizada; si falta se toma de la fila en `drive`.",
    )


@router.post(
    "/eliminar-pasivo",
    summary="Quitar candidato de la pantalla y guardarlo en pasivo (no vuelve con sync)",
)
def post_drive_clientes_eliminar_pasivo(
    body: EliminarCandidatoClientePasivoBody,
    db: Session = Depends(get_db),
    current: UserResponse = Depends(require_admin),
):
    email = (current.email or "").strip() or None
    return eliminar_candidato_cliente_pasivo(
        db,
        sheet_row_number=body.sheet_row_number,
        cedula_cmp=body.cedula_cmp,
        usuario_email=email,
    )


class ImportarClientesDriveBody(BaseModel):
    sheet_row_numbers: List[int] = Field(default_factory=list)
    comentario: Optional[str] = None


class ExportarCandidatosDriveExcelBody(BaseModel):
    """Exporta filas a Excel y las borra de la tabla `drive` en BD (vuelven con el próximo sync desde Google)."""

    modo: Literal["solo_no_seleccionable", "todos_candidatos"] = Field(
        "solo_no_seleccionable",
        description="solo_no_seleccionable = filas en rojo/ámbar; todos_candidatos = toda la lista actual de candidatos.",
    )


@router.post("/exportar-excel", summary="Excel candidatos Drive y borrado de filas en snapshot drive (admin)", dependencies=[Depends(require_it_master)])
def post_drive_clientes_exportar_excel(
    body: ExportarCandidatosDriveExcelBody,
    db: Session = Depends(get_db),
    current: UserResponse = Depends(require_admin),
):
    email = (current.email or "").strip() or "admin@sistema"
    content, filename = exportar_candidatos_drive_excel_y_borrar_filas(
        db, usuario_email=email, modo=body.modo
    )
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


@router.post(
    "/importar",
    summary="Insertar clientes seleccionados (parcial: las filas válidas se guardan; las fallidas quedan para revisar)",
)
def post_drive_clientes_importar(
    body: ImportarClientesDriveBody,
    db: Session = Depends(get_db),
    current: UserResponse = Depends(require_admin),
):
    email = (current.email or "").strip() or "admin@sistema"
    return importar_seleccion_desde_drive(
        db,
        usuario_email=email,
        comentario=(body.comentario or "").strip() or None,
        sheet_rows=body.sheet_row_numbers or [],
    )


@router.post("/importar-fila", summary="Insertar un candidato con payload tipo ClienteCreate (admin)")
def post_drive_clientes_importar_fila(
    body: ClienteDriveImportarFilaBody,
    db: Session = Depends(get_db),
    current: UserResponse = Depends(require_admin),
):
    """Validación Pydantic alineada a `ClienteCreate`; la cédula debe corresponder a la fila E del snapshot."""
    email = (current.email or "").strip() or "admin@sistema"
    return importar_fila_desde_drive(db, usuario_email=email, body=body)


@router.get("/auditoria", summary="Historial de importaciones desde Drive")
def get_drive_clientes_auditoria(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: UserResponse = Depends(require_admin),
):
    return listar_auditoria(db, page=page, per_page=per_page)
