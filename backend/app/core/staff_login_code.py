"""
Segundo factor del personal: código de un solo uso enviado al correo del usuario.

El desafío pendiente se guarda en `configuracion` (uno por usuario). El código y el
secreto del desafío solo se almacenan como HMAC.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from email.policy import SMTP
from email.utils import formatdate
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.configuracion import Configuracion

logger = logging.getLogger(__name__)

_PREFIX = "auth_codigo:"
CODIGO_TTL_SEC = 600
MAX_INTENTOS = 5
REENVIO_ESPERA_SEC = 60
ENVIOS_VENTANA_SEC = 900
MAX_ENVIOS_VENTANA = 5


def _hmac(valor: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), valor.encode(), hashlib.sha256).hexdigest()


def _key(owner: str) -> str:
    return f"{_PREFIX}{owner}"[:100]


def _load(db: Session, owner: str) -> tuple[Optional[Configuracion], dict[str, Any]]:
    row = (
        db.query(Configuracion)
        .filter(Configuracion.clave == _key(owner))
        .with_for_update()
        .populate_existing()
        .first()
    )
    try:
        data = json.loads(row.valor) if row and row.valor else {}
    except ValueError:
        data = {}
    return row, data if isinstance(data, dict) else {}


def _save(db: Session, owner: str, row: Optional[Configuracion], data: dict[str, Any]) -> None:
    raw = json.dumps(data)
    if row is None:
        db.add(Configuracion(clave=_key(owner), valor=raw))
    else:
        row.valor = raw
    db.commit()


def _invalido(detail: str = "El código venció. Vuelva a iniciar sesión.") -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def _envios_recientes(data: dict[str, Any], now: float) -> list[float]:
    return [float(t) for t in data.get("envios") or [] if now - float(t) < ENVIOS_VENTANA_SEC]


def _cerrar(db: Session, owner: str, row: Optional[Configuracion], data: dict[str, Any]) -> None:
    _save(db, owner, row, {"envios": _envios_recientes(data, time.time())})


def _smtp_utilizable(cfg: dict[str, Any]) -> bool:
    clave = str(cfg.get("smtp_password") or "").strip()
    return bool(cfg.get("smtp_host") and cfg.get("smtp_user") and clave and clave != "***")


def _config_smtp() -> Optional[dict[str, Any]]:
    from app.core.email_config_holder import _fallback_smtp_config, get_smtp_config
    from app.core.email_cuentas import (
        SERVICIO_COBROS,
        SERVICIO_ESTADO_CUENTA_OTP,
        SERVICIO_NOTIFICACIONES,
    )

    for servicio in (SERVICIO_ESTADO_CUENTA_OTP, SERVICIO_NOTIFICACIONES, SERVICIO_COBROS, None):
        cfg = get_smtp_config(servicio=servicio)
        if _smtp_utilizable(cfg):
            return cfg
    cfg = _fallback_smtp_config()
    return cfg if _smtp_utilizable(cfg) else None


def enviar_codigo(destino: str, codigo: str) -> bool:
    """Entrega el código solo al destinatario: sin copias y sin desvío por modo pruebas."""
    from app.core import email as mail

    cfg = _config_smtp()
    if cfg is None:
        logger.error("[LOGIN_CODIGO] No hay cuenta SMTP configurada.")
        return False
    # Mismo formato que los códigos de clientes, que sí llegan a itmaster@ y a Gmail.
    # El envío general bloquea itmaster@ como destinatario; este correo no pasa por ese filtro.
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    remitente = (cfg.get("from_email") or cfg.get("smtp_user") or "").strip()
    minutos = CODIGO_TTL_SEC // 60
    cuerpo = (
        f"Su código para ingresar a RapiCredit es: {codigo}\n\n"
        f"Vence en {minutos} minutos y sirve una sola vez. No lo comparta con nadie.\n\n"
        "Si usted no intentó ingresar, cambie su contraseña y avise al administrador."
    )
    msg = MIMEMultipart("alternative")
    msg.attach(MIMEText(cuerpo, "plain", "utf-8"))
    msg["Subject"] = "Código de acceso a RapiCredit"
    msg["From"] = remitente
    msg["To"] = destino
    msg["Date"] = formatdate(localtime=True)
    dominio = mail._message_id_domain(remitente, str(cfg.get("smtp_host") or ""))
    msg["Message-ID"] = f"<{uuid.uuid4().hex}@{dominio}>"
    msg_bytes = msg.as_string(policy=SMTP).replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
    destino_log = mail.mask_email_for_log(destino)
    try:
        rechazados = mail._smtp_deliver(
            cfg=cfg,
            port=int(cfg.get("smtp_port") or 587),
            use_tls=str(cfg.get("smtp_use_tls") or "true").lower() == "true",
            from_addr=remitente,
            all_recipients=[destino],
            msg_bytes=msg_bytes,
            smtp_session_metadata=None,
            t0_smtp=time.time(),
        )
    except Exception as exc:
        logger.error(
            "[LOGIN_CODIGO] Falló el envío destino=%s from=%s err=%s",
            destino_log,
            remitente,
            mail._sanitize_smtp_error(exc)[:200],
        )
        return False
    if rechazados:
        logger.error("[LOGIN_CODIGO] Gmail rechazó destino=%s from=%s", destino_log, remitente)
        return False
    logger.info("[LOGIN_CODIGO] aceptado destino=%s from=%s", destino_log, remitente)
    return True


def _emitir(db: Session, owner: str, row: Optional[Configuracion], previo: dict[str, Any], base: dict[str, Any]) -> str:
    now = time.time()
    envios = _envios_recientes(previo, now)
    if len(envios) >= MAX_ENVIOS_VENTANA:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Se enviaron demasiados códigos. Espere 15 minutos e intente de nuevo.",
        )
    secreto = secrets.token_urlsafe(32)
    codigo = f"{secrets.randbelow(1_000_000):06d}"
    data = {
        **base,
        "s": _hmac(f"s:{owner}:{secreto}"),
        "c": _hmac(f"c:{owner}:{secreto}:{codigo}"),
        "exp": now + CODIGO_TTL_SEC,
        "enviado": now,
        "intentos": 0,
        "envios": [*envios, now],
    }
    _save(db, owner, row, data)
    if not enviar_codigo(base["email"], codigo):
        row, actual = _load(db, owner)
        if actual.get("s") == data["s"]:
            _cerrar(db, owner, row, actual)
        else:
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_424_FAILED_DEPENDENCY,
            detail="No se pudo enviar el código a su correo. Intente de nuevo o avise al administrador.",
        )
    return f"{owner}.{secreto}"


def crear_desafio(db: Session, owner: str, email: str, version: int, remember: bool) -> str:
    row, previo = _load(db, owner)
    return _emitir(db, owner, row, previo, {"email": email, "tv": version, "rm": remember})


def _abrir(db: Session, desafio: str) -> tuple[str, str, Configuracion, dict[str, Any]]:
    owner, _, secreto = (desafio or "").partition(".")
    if not owner or not secreto:
        raise _invalido()
    row, data = _load(db, owner)
    guardado = str(data.get("s") or "")
    if row is None or not guardado or not hmac.compare_digest(guardado, _hmac(f"s:{owner}:{secreto}")):
        db.rollback()
        raise _invalido()
    if float(data.get("exp") or 0) <= time.time():
        _cerrar(db, owner, row, data)
        raise _invalido()
    return owner, secreto, row, data


def reenviar_desafio(db: Session, desafio: str) -> tuple[str, str]:
    owner, _, row, data = _abrir(db, desafio)
    espera = REENVIO_ESPERA_SEC - (time.time() - float(data.get("enviado") or 0))
    if espera > 0:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Espere {int(espera) + 1} segundos para pedir otro código.",
        )
    base = {k: data.get(k) for k in ("email", "tv", "rm")}
    return _emitir(db, owner, row, data, base), str(base["email"])


def email_de_desafio(db: Session, desafio: str) -> Optional[str]:
    owner, _, secreto = (desafio or "").partition(".")
    if not owner or not secreto:
        return None
    row = db.get(Configuracion, _key(owner))
    try:
        data = json.loads(row.valor) if row and row.valor else {}
    except ValueError:
        return None
    guardado = str(data.get("s") or "") if isinstance(data, dict) else ""
    if guardado and hmac.compare_digest(guardado, _hmac(f"s:{owner}:{secreto}")):
        return data.get("email")
    return None


def verificar_desafio(db: Session, desafio: str, codigo: str) -> dict[str, Any]:
    """Consume el desafío si el código es correcto."""
    owner, secreto, row, data = _abrir(db, desafio)
    esperado = _hmac(f"c:{owner}:{secreto}:{(codigo or '').strip()}")
    if not hmac.compare_digest(str(data.get("c") or ""), esperado):
        intentos = int(data.get("intentos") or 0) + 1
        if intentos >= MAX_INTENTOS:
            _cerrar(db, owner, row, data)
            raise _invalido("Demasiados intentos con el código. Vuelva a iniciar sesión.")
        data["intentos"] = intentos
        _save(db, owner, row, data)
        raise _invalido("Código incorrecto.")
    _cerrar(db, owner, row, data)
    return {"owner": owner, "email": data["email"], "tv": int(data.get("tv") or 0), "rm": bool(data.get("rm"))}
