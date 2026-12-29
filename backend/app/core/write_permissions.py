"""
Permisos de escritura por rol para la API de personal.

Se aplica desde `get_current_user` a toda petición POST/PUT/PATCH/DELETE, de modo que
una ruta nueva sin dependencia `require_*` tampoco quede abierta al rol de solo lectura.
Las dependencias `require_*` de cada ruta siguen aplicando restricciones adicionales.
"""
from __future__ import annotations

import re
from typing import Optional

from fastapi import HTTPException, status

from app.core.rol_normalization import canonical_rol

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_ADMIN = frozenset({"admin"})
_MANAGER = frozenset({"admin", "manager"})
_OPERATOR = frozenset({"admin", "manager", "operator"})
_DELETE_PRESTAMO = frozenset({"admin", "operator"})

# POST que solo consultan o transforman datos enviados por el propio usuario.
_READ_ONLY_POSTS = frozenset(
    {
        "/validadores/validar-campo",
        "/prestamos/cedula/batch",
        "/prestamos/check-cupo-cedulas",
        "/prestamos/cuotas/by-prestamo-ids",
        "/pagos/cedulas-reportar-bs/consultar-batch",
        "/pagos/comprobante-imagen/vista-web",
    }
)

_OPERATOR_PREFIXES = (
    "/configuracion/ai/chat",
    "/ai/training/ml-impago/predecir",
)

_ADMIN_PREFIXES = (
    "/configuracion",
    "/ai/training",
    "/analistas",
    "/concesionarios",
    "/modelos-vehiculos",
    "/reportes",
    "/criticos",
    "/conciliacion",
    "/admin/tasas-cambio",
)

_MANAGER_PREFIXES = ("/cobros/pagos-reportados",)

_REVISION_DELETE_PRESTAMO = re.compile(r"^/revision-manual/prestamos/\d+$")

_API_PREFIX = "/api/v1"


def _normalize_path(path: str) -> str:
    p = (path or "").rstrip("/") or "/"
    if p == _API_PREFIX or p.startswith(_API_PREFIX + "/"):
        p = p[len(_API_PREFIX):] or "/"
    return p


def _matches(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == pre or path.startswith(pre + "/") for pre in prefixes)


def roles_allowed_to_write(method: str, path: str) -> Optional[frozenset[str]]:
    """Roles que pueden ejecutar la petición; None si no es una escritura restringida."""
    m = (method or "").upper()
    if m not in WRITE_METHODS:
        return None
    p = _normalize_path(path)
    if m == "POST" and p in _READ_ONLY_POSTS:
        return None
    if m == "DELETE" and _REVISION_DELETE_PRESTAMO.match(p):
        return _DELETE_PRESTAMO
    if _matches(p, _OPERATOR_PREFIXES):
        return _OPERATOR
    if _matches(p, _ADMIN_PREFIXES):
        return _ADMIN
    if _matches(p, _MANAGER_PREFIXES):
        return _MANAGER
    return _OPERATOR


def enforce_write_permission(rol: Optional[str], method: str, path: str) -> None:
    allowed = roles_allowed_to_write(method, path)
    if allowed is None or canonical_rol(rol) in allowed:
        return
    if allowed is _ADMIN:
        detail = "Solo administradores pueden realizar esta acción."
    elif allowed is _MANAGER:
        detail = "Se requiere rol de gerente o administrador."
    elif allowed is _DELETE_PRESTAMO:
        detail = "Solo administrador u operador pueden eliminar prestamos."
    else:
        detail = "Su rol es de solo lectura y no puede modificar datos."
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
