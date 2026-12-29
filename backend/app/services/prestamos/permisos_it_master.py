# -*- coding: utf-8 -*-
"""Cambios de préstamo reservados a itmaster: aprobación, rechazo, titular y monto."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from app.core.it_master_access import IT_MASTER_EMAIL, assert_it_master, is_it_master_admin

# Transiciones operativas que el personal puede seguir haciendo.
_TRANSICIONES_OPERATIVAS = {
    "APROBADO": frozenset({"LIQUIDADO", "DESISTIMIENTO"}),
    "DESEMBOLSADO": frozenset({"LIQUIDADO", "DESISTIMIENTO"}),
    "LIQUIDADO": frozenset({"DESISTIMIENTO"}),
    "DESISTIMIENTO": frozenset({"LIQUIDADO"}),
}


def _estado(valor: Optional[str]) -> str:
    s = (valor or "").strip().upper()
    return {"PROBADO": "APROBADO", "RAFT": "DRAFT"}.get(s, s)


def transicion_estado_permitida(actual: Optional[str], nuevo: Optional[str]) -> bool:
    a, n = _estado(actual), _estado(nuevo)
    if not n or a == n:
        return True
    return n in _TRANSICIONES_OPERATIVAS.get(a, frozenset())


def _monto(valor: Any) -> Decimal:
    try:
        return Decimal(str(valor if valor is not None else 0)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return Decimal("NaN")


def assert_cambios_prestamo_permitidos(
    user: Any,
    prestamo: Any,
    *,
    estado: Optional[str] = None,
    cliente_id: Optional[int] = None,
    total_financiamiento: Any = None,
) -> None:
    if is_it_master_admin(user):
        return
    if estado is not None and not transicion_estado_permitida(prestamo.estado, estado):
        assert_it_master(
            user,
            f"Solo {IT_MASTER_EMAIL} puede aprobar, rechazar o hacer este cambio de estado del préstamo.",
        )
    if cliente_id is not None and int(cliente_id) != int(prestamo.cliente_id or 0):
        assert_it_master(user, f"Solo {IT_MASTER_EMAIL} puede cambiar el titular del préstamo.")
    if total_financiamiento is not None and _monto(total_financiamiento) != _monto(
        prestamo.total_financiamiento
    ):
        assert_it_master(user, f"Solo {IT_MASTER_EMAIL} puede cambiar el monto financiado del préstamo.")
