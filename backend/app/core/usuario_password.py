"""Asignación de clave de usuario: hash de acceso y copia cifrada para itmaster."""
from __future__ import annotations

from typing import Optional

from app.core.crypto import decrypt_value, encrypt_value
from app.core.security import get_password_hash
from app.models.user import User


def asignar_password(usuario: User, password: str) -> None:
    """Guarda el hash de login y la copia cifrada de la clave vigente."""
    usuario.password_hash = get_password_hash(password)
    usuario.password_cifrado = encrypt_value(password).decode("utf-8")


def leer_password_vigente(usuario: User) -> Optional[str]:
    """Devuelve la clave vigente si hay copia cifrada legible."""
    raw = (getattr(usuario, "password_cifrado", None) or "").strip()
    if not raw:
        return None
    try:
        return decrypt_value(raw.encode("utf-8"))
    except Exception:
        return None
