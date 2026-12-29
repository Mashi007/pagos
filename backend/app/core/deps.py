"""
Dependencias reutilizables para la API (autenticación, BD).
get_current_user: exige Bearer token válido; se usa en routers protegidos.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import threading
import time
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func as sa_func
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.env_admin_auth import is_configured_env_admin_email
from app.core.it_master_access import assert_it_master, is_it_master_email
from app.core.rol_normalization import canonical_rol
from app.core.security import decode_token
from app.core.session_revocation import ENV_ADMIN_OWNER, SessionState, load_state, owner_for_user
from app.core.user_utils import user_to_response
from app.core.write_permissions import enforce_write_permission
from app.models.finiquito import FiniquitoUsuarioAcceso
from app.models.user import User
from app.schemas.auth import UserResponse

security = HTTPBearer(auto_error=True)
security_optional_bearer = HTTPBearer(auto_error=False)


logger = logging.getLogger(__name__)

# Cache corto de UserResponse por email (reduce golpes a BD en auth/me y dependencias).
_AUTH_USER_CACHE_TTL_SEC = 45
_auth_user_cache: dict[str, tuple[UserResponse, SessionState, float]] = {}
_auth_user_cache_lock = threading.Lock()


def _auth_user_cache_get(email: str) -> Optional[tuple[UserResponse, SessionState]]:
    key = email.lower()
    now = time.monotonic()
    with _auth_user_cache_lock:
        entry = _auth_user_cache.get(key)
        if entry is None:
            return None
        user, state, expires_at = entry
        if now >= expires_at:
            _auth_user_cache.pop(key, None)
            return None
        return user, state


def _auth_user_cache_set(email: str, user: UserResponse, state: SessionState) -> None:
    key = email.lower()
    expires_at = time.monotonic() + _AUTH_USER_CACHE_TTL_SEC
    with _auth_user_cache_lock:
        _auth_user_cache[key] = (user, state, expires_at)


def invalidate_auth_user_cache(email: Optional[str] = None) -> None:
    with _auth_user_cache_lock:
        if email:
            _auth_user_cache.pop(email.strip().lower(), None)
        else:
            _auth_user_cache.clear()


def _ensure_session_active(state: SessionState, payload: dict) -> None:
    if not state.allows(payload):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión cerrada o revocada. Inicie sesión de nuevo.",
        )


# Roles estándar (RBAC - Role-Based Access Control)
# admin: Full access
# manager: Gestión operativa
# operator: Operaciones básicas
# viewer: Solo lectura

def _fake_user_response(email: str) -> UserResponse:
    """Usuario mínimo cuando no existe en BD (admin desde env)."""
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return UserResponse(
        id=1,
        email=email.lower(),
        nombre="Admin",
        apellido="Sistema",
        cargo="Administrador",
        rol="admin",
        is_active=True,
        created_at=now,
        updated_at=now,
        last_login=now,
    )


def staff_user_from_access_token_payload(db: Session, payload: dict) -> UserResponse:
    """
    Resuelve UserResponse desde un JWT de acceso de personal (no scope finiquito).
    """
    if payload.get("scope") == "finiquito":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token no valido para sesion de personal",
        )
    sub = payload.get("sub") or payload.get("email")
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido",
        )
    email = (sub if "@" in str(sub) else f"{sub}@admin.local").strip().lower()
    cached = _auth_user_cache_get(email)
    if cached is not None:
        user, state = cached
        _ensure_session_active(state, payload)
        return user
    try:
        u = db.query(User).filter(sa_func.lower(User.email) == email).first()
        if u and u.is_active:
            result = user_to_response(u)
            state = load_state(db, owner_for_user(u))
        elif u is None and is_configured_env_admin_email(email):
            result = _fake_user_response(email)
            state = load_state(db, ENV_ADMIN_OWNER)
        else:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Usuario no encontrado o inactivo",
            )
    except OperationalError as e:
        logger.warning("get_current_user: fallo de BD al cargar usuario: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Servicio no disponible. Reintente en unos segundos.",
        )
    _auth_user_cache_set(email, result, state)
    _ensure_session_active(state, payload)
    return result


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
) -> UserResponse:
    """
    Obtiene el usuario actual a partir del Bearer token (desde BD o admin env).
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No se proporcionó token",
        )
    payload = decode_token(credentials.credentials)
    if not payload or payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado",
        )
    if payload.get("scope") == "finiquito":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Use el token solo en el portal Finiquito",
        )
    current = staff_user_from_access_token_payload(db, payload)
    enforce_write_permission(current.rol, request.method, request.url.path)
    try:
        request.state.user = current
    except Exception:
        logger.debug("No se pudo adjuntar user a request.state", exc_info=True)
    return current


def require_admin(
    current: UserResponse = Depends(get_current_user),
) -> UserResponse:
    """Solo rol admin (acceso total)."""
    if canonical_rol(current.rol) != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo administradores pueden acceder a este recurso.",
        )
    return current


def require_it_master_admin(
    current: UserResponse = Depends(require_admin),
) -> UserResponse:
    """Solo itmaster@rapicreditca.com. Otros usuarios con rol admin no califican."""
    if not is_it_master_email(current.email):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo itmaster@rapicreditca.com puede editar Pagos confirmados manualmente.",
        )
    return current


def require_it_master(
    current: UserResponse = Depends(require_admin),
) -> UserResponse:
    """Solo itmaster@ para acciones reservadas al administrador IT."""
    assert_it_master(current)
    return current


def require_admin_or_operator(
    current: UserResponse = Depends(get_current_user),
) -> UserResponse:
    """Panel de gestión Finiquito (bandejas): admin, operario o gerente (rutas /finiquito/admin)."""
    rol = canonical_rol(current.rol)
    if rol not in ("admin", "operator", "manager"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere rol de administrador, operario o gerente.",
        )
    return current


def require_manager_or_admin(
    current: UserResponse = Depends(get_current_user),
) -> UserResponse:
    """Solo rol manager o admin (gestión operativa)."""
    rol = canonical_rol(current.rol)
    if rol not in ("admin", "manager"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere rol de gerente o administrador.",
        )
    return current


def require_operator_or_higher(
    current: UserResponse = Depends(get_current_user),
) -> UserResponse:
    """Rol operator, manager o admin (operaciones)."""
    rol = canonical_rol(current.rol)
    if rol not in ("admin", "manager", "operator"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere acceso de operario o superior.",
        )
    return current


def forbid_operator_clientes_gestion(
    current: UserResponse = Depends(require_operator_or_higher),
) -> UserResponse:
    """
    CRM / gestión de clientes (KPIs, alta/edición/baja, carga masiva, revisar).
    Operadores, gerentes y admin tienen acceso; el rol de solo lectura no.
    Se mantiene el nombre de la dependencia por compatibilidad con rutas existentes.
    """
    return current




def require_auditoria_cartera_access(
    current_user: UserResponse = Depends(get_current_user),
) -> UserResponse:
    """Auditoria de cartera: denegado a rol operator / viewer."""
    r = canonical_rol(current_user.rol)
    if r not in ("admin", "manager"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="La auditoria de cartera no esta disponible para su rol.",
        )
    return current_user


def get_finiquito_usuario_acceso(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_optional_bearer),
    db: Session = Depends(get_db),
) -> FiniquitoUsuarioAcceso:
    """
    Usuario del portal Finiquito (JWT con scope=finiquito, sub=id en finiquito_usuario_acceso).
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No se proporcionó token",
        )
    payload = decode_token(credentials.credentials)
    if not payload or payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado",
        )
    if payload.get("scope") != "finiquito":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token no válido para el portal Finiquito",
        )
    sub = payload.get("sub")
    if sub is None or str(sub).strip() == "":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido",
        )
    try:
        uid = int(sub)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido",
        )
    u = (
        db.query(FiniquitoUsuarioAcceso)
        .filter(
            FiniquitoUsuarioAcceso.id == uid,
            FiniquitoUsuarioAcceso.is_active.is_(True),
        )
        .first()
    )
    if not u:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario Finiquito inactivo o inexistente",
        )
    return u


def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(
        HTTPBearer(auto_error=False)
    ),
    db: Session = Depends(get_db),
) -> Optional[UserResponse]:
    """
    Usuario actual si hay Bearer token válido; None en caso contrario.
    """
    if not credentials or not credentials.credentials:
        return None
    payload = decode_token(credentials.credentials)
    if not payload or payload.get("type") != "access":
        return None
    if payload.get("scope") == "finiquito":
        return None
    try:
        return staff_user_from_access_token_payload(db, payload)
    except HTTPException as e:
        if e.status_code == status.HTTP_401_UNAUTHORIZED:
            return None
        raise


@dataclass
class ComprobanteImagenReader:
    """Quién solicita GET /pagos/comprobante-imagen/{id}: personal o portal Finiquito."""

    staff: Optional[UserResponse] = None
    finiquito: Optional[FiniquitoUsuarioAcceso] = None


def get_comprobante_imagen_reader(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_optional_bearer),
    db: Session = Depends(get_db),
) -> ComprobanteImagenReader:
    """
    Bearer de personal (tabla users) o JWT portal Finiquito (misma ruta de comprobante).
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No se proporcionó token",
        )
    payload = decode_token(credentials.credentials)
    if not payload or payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado",
        )
    if payload.get("scope") == "finiquito":
        sub = payload.get("sub")
        if sub is None or str(sub).strip() == "":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token inválido",
            )
        try:
            uid = int(sub)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token inválido",
            )
        u = (
            db.query(FiniquitoUsuarioAcceso)
            .filter(
                FiniquitoUsuarioAcceso.id == uid,
                FiniquitoUsuarioAcceso.is_active.is_(True),
            )
            .first()
        )
        if not u:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Usuario Finiquito inactivo o inexistente",
            )
        return ComprobanteImagenReader(finiquito=u)
    staff = staff_user_from_access_token_payload(db, payload)
    return ComprobanteImagenReader(staff=staff)
