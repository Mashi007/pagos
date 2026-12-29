"""
Revocación de sesiones de personal.

Cada token lleva `tv` (versión de sesiones del usuario) y `sid` (identificador de la sesión).
Cambiar la contraseña o desactivar al usuario incrementa la versión; el logout revoca solo su `sid`.
El estado se guarda en la tabla `configuracion` para no depender de cambios de esquema.
"""
from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models.configuracion import Configuracion

_PREFIX = "auth_sesion:"
_REVOKED_TTL_SEC = 31 * 24 * 3600


@dataclass
class SessionState:
    version: int = 0
    revoked: dict[str, float] = field(default_factory=dict)

    def allows(self, payload: dict) -> bool:
        try:
            tv = int(payload.get("tv") or 0)
        except (TypeError, ValueError):
            return False
        if tv != self.version:
            return False
        sid = payload.get("sid")
        return not (sid and sid in self.revoked)


def _key(owner: str) -> str:
    return f"{_PREFIX}{owner}"[:100]


def owner_for_user(user) -> str:
    return f"u{user.id}"


ENV_ADMIN_OWNER = "env_admin"


def _parse(raw: str | None) -> SessionState:
    try:
        data = json.loads(raw or "{}")
        now = time.time()
        revoked = {str(k): float(v) for k, v in (data.get("r") or {}).items() if float(v) > now}
        return SessionState(int(data.get("v") or 0), revoked)
    except (ValueError, TypeError, AttributeError):
        return SessionState()


def load_state(db: Session, owner: str) -> SessionState:
    row = db.get(Configuracion, _key(owner))
    return _parse(row.valor if row else None)


def _save(db: Session, owner: str, state: SessionState) -> None:
    raw = json.dumps({"v": state.version, "r": state.revoked})
    row = db.get(Configuracion, _key(owner))
    if row is None:
        db.add(Configuracion(clave=_key(owner), valor=raw))
    else:
        row.valor = raw


def revoke_all(db: Session, owner: str) -> None:
    """Invalida todas las sesiones del usuario. El llamador hace commit."""
    state = load_state(db, owner)
    _save(db, owner, SessionState(state.version + 1, {}))


def revoke_session(db: Session, owner: str, payload: dict) -> None:
    """Invalida la sesión del token. El llamador hace commit."""
    state = load_state(db, owner)
    if not state.allows(payload):
        return
    sid = payload.get("sid")
    if not sid:
        revoke_all(db, owner)
        return
    state.revoked[str(sid)] = time.time() + _REVOKED_TTL_SEC
    _save(db, owner, state)


def new_claims(db: Session, owner: str, sid: str | None = None) -> dict:
    return {"tv": load_state(db, owner).version, "sid": sid or secrets.token_hex(12)}
