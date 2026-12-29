"""
Horario de sesiones de personal (America/Caracas).

Toda sesión vence en el siguiente cierre diario (22:00). Entre el cierre y la apertura
de la mañana solo pueden iniciar sesión los usuarios con rol operador.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status

from app.core.config import settings
from app.core.rol_normalization import canonical_rol

ZONA = ZoneInfo("America/Caracas")
CLAIM_CIERRE = "sx"


def ahora() -> datetime:
    return datetime.now(ZONA)


def activo() -> bool:
    return bool(settings.AUTH_CIERRE_DIARIO_ENABLED)


def es_horario_nocturno(momento: Optional[datetime] = None) -> bool:
    hora = (momento or ahora()).astimezone(ZONA).hour
    return hora >= settings.AUTH_HORA_CIERRE or hora < settings.AUTH_HORA_APERTURA


def puede_ingresar(rol: Optional[str], momento: Optional[datetime] = None) -> bool:
    if not activo() or not es_horario_nocturno(momento):
        return True
    return canonical_rol(rol) == "operator"


def assert_puede_ingresar(rol: Optional[str]) -> None:
    if not puede_ingresar(rol):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Entre las {settings.AUTH_HORA_CIERRE:02d}:00 y las {settings.AUTH_HORA_APERTURA:02d}:00 "
                "(hora de Caracas) solo pueden ingresar los operadores."
            ),
        )


def proximo_cierre(momento: Optional[datetime] = None) -> int:
    """Timestamp Unix del próximo cierre diario."""
    local = (momento or ahora()).astimezone(ZONA)
    cierre = local.replace(hour=settings.AUTH_HORA_CIERRE, minute=0, second=0, microsecond=0)
    if cierre <= local:
        cierre += timedelta(days=1)
    return int(cierre.timestamp())


def sesion_vigente(payload: dict, rol: Optional[str]) -> bool:
    if not activo():
        return True
    try:
        cierre = int(payload.get(CLAIM_CIERRE) or 0)
    except (TypeError, ValueError):
        return False
    momento = ahora()
    return cierre > momento.timestamp() and puede_ingresar(rol, momento)


def limitar_expiracion(segundos: int, cierre: Optional[int]) -> int:
    if cierre is None:
        return segundos
    restante = int(cierre - ahora().timestamp())
    return max(1, min(segundos, restante))
