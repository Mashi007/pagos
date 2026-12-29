# -*- coding: utf-8 -*-
"""Acceso restringido al administrador IT (itmaster@rapicreditca.com)."""
from __future__ import annotations

from typing import Any, Optional

from fastapi import HTTPException, status

from app.core.rol_normalization import canonical_rol

IT_MASTER_EMAIL = "itmaster@rapicreditca.com"


def is_it_master_email(email: Optional[str]) -> bool:
    return (email or "").strip().lower() == IT_MASTER_EMAIL


def is_it_master_admin(user: Any) -> bool:
    return is_it_master_email(getattr(user, "email", None)) and canonical_rol(
        getattr(user, "rol", None)
    ) == "admin"


def assert_it_master(user: Any, detail: Optional[str] = None) -> None:
    if not is_it_master_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail or f"Solo {IT_MASTER_EMAIL} puede realizar esta acción.",
        )
