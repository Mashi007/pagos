"""
Endpoints de autenticación (login, refresh, me, logout)
"""
import hmac
import logging
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional, Union

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.client_ip import resolve_client_ip
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import invalidate_auth_user_cache, staff_user_from_access_token_payload
from app.core.env_admin_auth import is_configured_env_admin_email
from app.core import staff_login_code, staff_session_schedule
from app.core.email import mask_email_for_log
from app.core.rate_limit_store import check_rate_limit_redis
from app.core.redis_client import get_redis_client
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    get_password_hash,
    verify_password,
)
from app.core.session_revocation import (
    ENV_ADMIN_OWNER,
    load_state,
    new_claims,
    owner_for_user,
    revoke_session,
)
from app.core.user_utils import user_to_response
from app.models.user import User
from app.schemas.auth import (
    LogoutRequest,
    LoginChallengeResponse,
    LoginRequest,
    LoginResendRequest,
    LoginVerifyRequest,
    LoginResponse,
    RefreshRequest,
    UserResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter()
security = HTTPBearer(auto_error=False)

# Rate limiting: Redis si hay REDIS_URL (sobrevive reinicios); memoria como respaldo.
_LOGIN_ATTEMPTS: dict[str, list[float]] = defaultdict(list)
_LOGIN_RATE_LIMIT_WINDOW = 60  # segundos
_LOGIN_RATE_LIMIT_MAX = 5  # intentos por ventana

# Fallos de login por cuenta, independientes de la IP.
_LOGIN_FAILURES_BY_EMAIL: dict[str, list[float]] = defaultdict(list)
_LOGIN_FAILURES_WINDOW = 900  # 15 minutos
_LOGIN_FAILURES_MAX = 10


def _redis_call(metodo: str, *args):
    """Ejecuta una orden en Redis; None si no hay Redis o falla."""
    client = get_redis_client()
    if not client:
        return None
    try:
        return getattr(client, metodo)(*args)
    except Exception as e:
        logger.warning("Rate limit de login: Redis no disponible: %s", e)
        return None


def _account_key(email: str) -> str:
    return f"rate_limit:login_fail:{email}"


def _check_account_lock(email: str) -> None:
    now = time.time()
    failures = _LOGIN_FAILURES_BY_EMAIL[email]
    failures[:] = [t for t in failures if now - t < _LOGIN_FAILURES_WINDOW]
    previos = int(_redis_call("get", _account_key(email)) or 0)
    if max(previos, len(failures)) >= _LOGIN_FAILURES_MAX:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Demasiados intentos fallidos para esta cuenta. Espere 15 minutos e intente de nuevo.",
        )


def _login_failed(email: str) -> HTTPException:
    total = _redis_call("incr", _account_key(email))
    if total == 1:
        _redis_call("expire", _account_key(email), _LOGIN_FAILURES_WINDOW)
    _LOGIN_FAILURES_BY_EMAIL[email].append(time.time())
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Credenciales incorrectas")


def _access_seconds(cierre: Optional[int]) -> int:
    return staff_session_schedule.limitar_expiracion(settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60, cierre)


def _issue_tokens(
    db: Session,
    email: str,
    owner: str,
    remember: bool,
    sid: Optional[str] = None,
    cierre: Optional[int] = None,
) -> tuple[str, str]:
    claims = new_claims(db, owner, sid)
    refresh_days = settings.REMEMBER_ME_REFRESH_TOKEN_EXPIRE_DAYS if remember else None
    access_extra = {"email": email, **claims}
    refresh_extra = {**claims, "rm": remember}
    if staff_session_schedule.activo():
        cierre = cierre or staff_session_schedule.proximo_cierre()
        now = int(time.time())
        access_extra.update({
            staff_session_schedule.CLAIM_CIERRE: cierre,
            "exp": min(cierre, now + settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60),
        })
        refresh_extra.update({
            staff_session_schedule.CLAIM_CIERRE: cierre,
            "exp": min(cierre, now + (refresh_days or settings.REFRESH_TOKEN_EXPIRE_DAYS) * 86400),
        })
    access = create_access_token(subject=email, extra=access_extra)
    refresh_tok = create_refresh_token(subject=email, expire_days=refresh_days, extra=refresh_extra)
    return access, refresh_tok


REFRESH_COOKIE = "rc_refresh"
REFRESH_COOKIE_PATH = "/api/v1/auth"


def _set_refresh_cookie(response: Response, token: str, remember: bool) -> None:
    """Refresh token fuera del alcance de JavaScript. Sin 'Recordarme' es cookie de sesion."""
    max_age = settings.REMEMBER_ME_REFRESH_TOKEN_EXPIRE_DAYS * 86400 if remember else None
    response.set_cookie(
        REFRESH_COOKIE, token, max_age=max_age, path=REFRESH_COOKIE_PATH,
        httponly=True, secure=True, samesite="strict",
    )


def _completar_login(
    db: Session, user: UserResponse, owner: str, remember: bool, u: Optional[User], response: Response
) -> LoginResponse:
    staff_session_schedule.assert_puede_ingresar(user.rol)
    if u is not None:
        u.last_login = datetime.utcnow()
        db.commit()
        db.refresh(u)
        user = user_to_response(u)
    cierre = staff_session_schedule.proximo_cierre() if staff_session_schedule.activo() else None
    access_token, refresh_token = _issue_tokens(db, user.email, owner, remember, cierre=cierre)
    _set_refresh_cookie(response, refresh_token, remember)
    return LoginResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=_access_seconds(cierre),
        user=user,
    )


def _respuesta_desafio(desafio: str, email: str) -> LoginChallengeResponse:
    return LoginChallengeResponse(
        desafio=desafio,
        correo=mask_email_for_log(email),
        codigo_expira_en=staff_login_code.CODIGO_TTL_SEC,
        reenviar_en=staff_login_code.REENVIO_ESPERA_SEC,
    )


def _tras_credenciales(
    db: Session, user: UserResponse, owner: str, remember: bool, u: Optional[User], response: Response
) -> Union[LoginResponse, LoginChallengeResponse]:
    staff_session_schedule.assert_puede_ingresar(user.rol)
    if not settings.AUTH_2FA_EMAIL_ENABLED:
        return _completar_login(db, user, owner, remember, u, response)
    version = load_state(db, owner).version
    desafio = staff_login_code.crear_desafio(db, owner, user.email, version, remember)
    return _respuesta_desafio(desafio, user.email)


@router.get("/status")
def auth_status():
    """Diagnóstico: indica si auth está configurado (sin revelar datos)."""
    configured = bool(settings.ADMIN_EMAIL and settings.ADMIN_PASSWORD)
    return {
        "auth_configured": configured,
        "message": "Auth configurado. Use POST /api/v1/auth/login." if configured else "Configure ADMIN_EMAIL y ADMIN_PASSWORD en el servidor.",
    }


def _fake_user(email: str) -> UserResponse:
    """Usuario mínimo para auth sin tabla users (admin desde env)."""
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


def _get_client_ip(request: Request) -> str:
    """Obtiene la IP del cliente."""
    return resolve_client_ip(request)


def _check_login_rate_limit(ip: str) -> None:
    """Lanza 429 si se supera el límite de intentos de login por IP."""
    if check_rate_limit_redis(
        "login_ip", ip, _LOGIN_RATE_LIMIT_WINDOW, _LOGIN_RATE_LIMIT_MAX,
        "Demasiados intentos de inicio de sesión. Espere un minuto e intente de nuevo.",
    ):
        return
    now = time.time()
    attempts = _LOGIN_ATTEMPTS[ip]
    # Eliminar intentos fuera de la ventana
    attempts[:] = [t for t in attempts if now - t < _LOGIN_RATE_LIMIT_WINDOW]
    if len(attempts) >= _LOGIN_RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Demasiados intentos de inicio de sesión. Espere un minuto e intente de nuevo.",
        )
    attempts.append(now)


def _reset_login_limits(ip: str, email: str) -> None:
    _LOGIN_ATTEMPTS[ip] = []
    _LOGIN_FAILURES_BY_EMAIL.pop(email, None)
    _redis_call("delete", f"rate_limit:login_ip:{ip}", _account_key(email))


@router.post("/login", response_model=Union[LoginResponse, LoginChallengeResponse])
def login(credentials: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Login con email y contraseña. Primero busca usuario en BD; si no existe, usa admin desde env."""
    client_ip = _get_client_ip(request)
    _check_login_rate_limit(client_ip)

    email = credentials.email.lower().strip()

    _check_account_lock(email)

    remember = bool(credentials.remember)

    # 1) Buscar usuario en BD
    u = db.query(User).filter(User.email == email).first()
    if u:
        if not u.is_active or not verify_password(credentials.password, u.password_hash):
            raise _login_failed(email)
        _reset_login_limits(client_ip, email)
        return _tras_credenciales(db, user_to_response(u), owner_for_user(u), remember, u, response)

    # 2) Fallback: admin desde env
    if not settings.ADMIN_EMAIL or not settings.ADMIN_PASSWORD:
        raise _login_failed(email)
    admin_email_normalized = settings.ADMIN_EMAIL.lower().strip()
    hashed = get_password_hash(settings.ADMIN_PASSWORD)
    password_ok = verify_password(credentials.password, hashed)
    email_ok = email == admin_email_normalized

    if not (email_ok and password_ok):
        raise _login_failed(email)
    _reset_login_limits(client_ip, email)
    return _tras_credenciales(db, _fake_user(settings.ADMIN_EMAIL), ENV_ADMIN_OWNER, remember, None, response)


@router.post("/login/verificar", response_model=LoginResponse)
def verificar_codigo_login(body: LoginVerifyRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Segundo paso del login: valida el código enviado por correo y abre la sesión."""
    email = staff_login_code.email_de_desafio(db, body.desafio)
    if email:
        request.state.login_email = email
        _check_account_lock(email)
    try:
        datos = staff_login_code.verificar_desafio(db, body.desafio, body.codigo)
    except HTTPException:
        if email:
            _LOGIN_FAILURES_BY_EMAIL[email].append(time.time())
        raise
    email, owner = datos["email"], datos["owner"]
    if load_state(db, owner).version != datos["tv"]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="El código venció. Vuelva a iniciar sesión.")
    u = db.query(User).filter(User.email == email).first()
    if u is not None and u.is_active and owner_for_user(u) == owner:
        user = user_to_response(u)
    elif u is None and owner == ENV_ADMIN_OWNER and is_configured_env_admin_email(email):
        user = _fake_user(email)
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Usuario no encontrado o inactivo")
    _LOGIN_FAILURES_BY_EMAIL.pop(email, None)
    return _completar_login(db, user, owner, datos["rm"], u, response)


@router.post("/login/reenviar", response_model=LoginChallengeResponse)
def reenviar_codigo_login(body: LoginResendRequest, request: Request, db: Session = Depends(get_db)):
    """Envía un código nuevo para un login pendiente."""
    email = staff_login_code.email_de_desafio(db, body.desafio)
    if email:
        request.state.login_email = email
        _check_account_lock(email)
    desafio, email = staff_login_code.reenviar_desafio(db, body.desafio)
    return _respuesta_desafio(desafio, email)


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    body: Optional[LogoutRequest] = Body(None),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db),
):
    """Cierre de sesión: revoca los tokens de la sesión actual."""
    payload = None
    cookie_token = request.cookies.get(REFRESH_COOKIE) or (body.refresh_token if body else None)
    response.delete_cookie(REFRESH_COOKIE, path=REFRESH_COOKIE_PATH, secure=True, httponly=True, samesite="strict")
    if cookie_token:
        candidate = decode_token(cookie_token)
        if candidate and candidate.get("type") == "refresh":
            payload = candidate
    if payload is None and credentials and credentials.credentials:
        candidate = decode_token(credentials.credentials)
        if candidate and candidate.get("type") == "access" and candidate.get("scope") != "finiquito":
            payload = candidate
    sub = (payload or {}).get("sub")
    if sub:
        email = str(sub).strip().lower()
        u = db.query(User).filter(User.email == email).first()
        owner = owner_for_user(u) if u else (ENV_ADMIN_OWNER if is_configured_env_admin_email(email) else None)
        if owner:
            revoke_session(db, owner, payload)
            db.commit()
            invalidate_auth_user_cache(email)
    return {"message": "Sesión cerrada"}


@router.post("/refresh")
def refresh(
    request: Request,
    response: Response,
    body: Optional[RefreshRequest] = Body(None),
    db: Session = Depends(get_db),
):
    """Obtener nuevo access_token desde la cookie de refresco."""
    token = request.cookies.get(REFRESH_COOKIE) or (body.refresh_token if body else None)
    payload = decode_token(token) if token else None
    if not payload or payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de refresco inválido o expirado",
        )
    sub = payload.get("sub")
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido",
        )
    email = sub if "@" in sub else f"{sub}@admin.local"
    u = db.query(User).filter(User.email == email).first()
    if u and u.is_active:
        user = user_to_response(u)
        owner = owner_for_user(u)
    elif u is None and is_configured_env_admin_email(email):
        user = _fake_user(email)
        owner = ENV_ADMIN_OWNER
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de refresco invalido o usuario inexistente",
        )
    if not load_state(db, owner).allows(payload) or not staff_session_schedule.sesion_vigente(payload, user.rol):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión cerrada o revocada. Inicie sesión de nuevo.",
        )
    cierre = payload.get(staff_session_schedule.CLAIM_CIERRE) if staff_session_schedule.activo() else None
    access_token, new_refresh = _issue_tokens(
        db, user.email, owner, bool(payload.get("rm")), payload.get("sid"), cierre=cierre
    )
    _set_refresh_cookie(response, new_refresh, bool(payload.get("rm")))
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": _access_seconds(cierre),
        "user": user,
    }


@router.get("/me", response_model=UserResponse)
def me(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db),
):
    """Devuelve el usuario actual a partir del Bearer token (desde BD o admin env)."""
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
    return staff_user_from_access_token_payload(db, payload)


@router.post("/clear-rate-limits")
def clear_rate_limits(
    x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret"),
):
    """
    Endpoint solo para admin: limpia todos los rate limits de login.
    Requiere header X-Admin-Secret que coincida con ADMIN_SECRET_CLEAR_LIMITS.
    Uso: POST /api/v1/auth/clear-rate-limits
         Header: X-Admin-Secret: tu_secreto
    """
    secret = getattr(settings, "ADMIN_SECRET_CLEAR_LIMITS", None)
    if not secret or not secret.strip():
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="ADMIN_SECRET_CLEAR_LIMITS no configurado en servidor",
        )
    
    if not x_admin_secret or not hmac.compare_digest(x_admin_secret.strip().encode(), secret.strip().encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Secreto inválido",
        )
    
    num_ips_login = len(_LOGIN_ATTEMPTS)

    _LOGIN_ATTEMPTS.clear()
    _LOGIN_FAILURES_BY_EMAIL.clear()
    client = get_redis_client()
    if client:
        for patron in ("rate_limit:login_ip:*", "rate_limit:login_fail:*"):
            for key in client.scan_iter(patron):
                client.delete(key)

    logger.info("Rate limits de login limpiados: %s IPs", num_ips_login)

    return {
        "message": "Rate limits limpiados exitosamente",
        "ips_login_cleared": num_ips_login,
    }
