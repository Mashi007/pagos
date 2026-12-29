"""
Endpoints PÚBLICOS del módulo Cobros (formulario de reporte de pago).

SEGURIDAD: Sin login de panel. Por defecto rapicredit-cobros exige OTP por correo y JWT cobros_public
en validar-cedula, digitalizar-comprobante y enviar-reporte. COBROS_PUBLICO_OTP_DISABLED=True lo desactiva.
El bypass por origen=infopagos solo aplica cuando la petición trae Bearer válido de staff.
Estado de cuenta publico usa endpoints propios con OTP (no este flag).
"""

import logging
import secrets
import re
import string
from datetime import date, datetime, timedelta, timezone
from time import perf_counter
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request, Query, BackgroundTasks
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import select, and_

from app.core.database import get_db, SessionLocal
from app.core.cobros_public_rate_limit import (
    get_client_ip,
    check_rate_limit_validar_cedula,
    check_rate_limit_enviar_reporte,
    check_rate_limit_cobros_public_solicitar,
    check_rate_limit_cobros_public_verificar,
    check_rate_limit_identity,
)
from app.models.cliente import Cliente
from app.models.pago_reportado import PagoReportado
from app.models.cobros_publico_codigo import CobrosPublicoCodigo
from app.api.v1.endpoints.validadores import validate_cedula
from app.utils.cedula_almacenamiento import expr_cedula_normalizada_para_comparar
from app.services.cobros.cedula_reportar_bs_service import (
    cedula_autorizada_para_bs,
    obtener_fuente_tasa_lista_bs,
)
from app.services.tasa_cambio_service import normalizar_fuente_tasa
from app.services.pagos_gmail.gemini_async import (
    compare_form_with_image_async,
    extract_infopagos_campos_desde_comprobante_async,
)
from app.services.cobros.recibo_pdf import (
    RECIBO_TEXTO_CUOTA_EN_REVISION_CLIENTE,
    WHATSAPP_LINK,
)
from app.services.documentos_cliente_centro import generar_recibo_pdf_desde_pago_reportado
from app.services.cobros.recibo_cuotas_lookup import (
    texto_cuotas_aplicadas_pago_id,
    texto_cuotas_aplicadas_pago_reportado,
)
from app.services.cobros import cobros_publico_reporte_service as cpr
from app.services.cobros import binance_aprobacion_automatica as baa
from app.services.cobros import digitalizacion_revision_manual as drm
from app.services.cobros import infopagos_escaner_borrador_service as ieb
from app.services.pagos_gmail.parse_campos_comprobante import ocr_borroso_indicado_en_texto
from app.core.email import cobros_recibo_attachments_or_oversize_note, send_email
from app.services.notificaciones_exclusion_desistimiento import (
    cliente_bloqueado_por_desistimiento,
    cliente_bloqueado_portal_por_desistimiento,
)
from app.core.deps import staff_user_from_access_token_payload
from app.core.rol_normalization import canonical_rol
from app.core.security import decode_token, create_recibo_infopagos_token, create_cobros_public_token
from app.core.write_permissions import enforce_write_permission
from app.schemas.auth import UserResponse
from app.core.config import settings
from app.core.encoding_config import texto_cliente_para_ui
from app.core.email_config_holder import get_email_activo_servicio
from app.utils.cliente_emails import emails_destino_desde_objeto, unir_destinatarios_log
from app.api.v1.endpoints.cobros.routes import reportado_falla_validadores_cobros, actualizar_flag_falla_validadores
from app.api.v1.endpoints.estado_cuenta_publico.routes import (
    MSG_ESTADO_CUENTA_CODIGO_NO_ENVIADO,
    MSG_ESTADO_CUENTA_SIN_EMAIL_VALIDO,
)

logger = logging.getLogger(__name__)


def _elapsed_ms(start_perf: float) -> float:
    return round((perf_counter() - start_perf) * 1000, 2)

router = APIRouter(dependencies=[])


def _procesar_recibo_y_correo_aprobado_background(
    pago_reportado_id: int,
    referencia: str,
    cliente_id: int,
    canal: str,
) -> None:
    """
    Tareas no críticas (PDF + correo) en segundo plano para no bloquear el POST.
    """
    db_bg = SessionLocal()
    try:
        pr = db_bg.execute(
            select(PagoReportado).where(PagoReportado.id == int(pago_reportado_id))
        ).scalars().first()
        cliente = db_bg.execute(
            select(Cliente).where(Cliente.id == int(cliente_id))
        ).scalars().first()
        if not pr or not cliente:
            logger.warning(
                "[%s] Background recibo: pago/cliente no encontrado (pago_id=%s cliente_id=%s)",
                canal,
                pago_reportado_id,
                cliente_id,
            )
            return

        pdf_bytes = generar_recibo_pdf_desde_pago_reportado(db_bg, pr)
        pr.recibo_pdf = pdf_bytes

        to_emails = emails_destino_desde_objeto(cliente)
        if cliente_bloqueado_por_desistimiento(
            db_bg,
            cliente_id=cliente.id,
            cedula=cliente.cedula,
            email=(to_emails[0] if to_emails else ""),
        ):
            logger.info(
                "[%s] Bloqueo recibo ref=%s: cliente_id=%s LIQUIDADO/DESISTIMIENTO (sin cartera activa)",
                canal,
                referencia,
                cliente.id,
            )
            to_emails = []

        if to_emails:
            att, size_note = cobros_recibo_attachments_or_oversize_note(
                f"recibo_{referencia}.pdf", pdf_bytes
            )
            if canal == "INFOPAGOS":
                subject = f"Recibo de pago {cpr.referencia_display(referencia)}"
                body_intro = "Se ha registrado un pago a su nombre."
            else:
                subject = (
                    f"Recibo de reporte de pago {cpr.referencia_display(referencia)}"
                )
                body_intro = "Se ha recibido su reporte de pago."
            body = (
                f"{body_intro}\n\n"
                f"Número de referencia: {cpr.referencia_display(referencia)}\n\n"
                + (
                    "El recibo se adjunta en PDF.\n\n"
                    if att
                    else "El recibo no se adjunta en este correo (archivo demasiado grande para el servidor de correo).\n\n"
                )
                + f"Si necesita información adicional, contáctenos por WhatsApp: {WHATSAPP_LINK}\n\n"
                + size_note
                + "RapiCredit C.A."
            )
            ok_mail, err_mail = send_email(
                to_emails,
                subject,
                body,
                attachments=att,
                servicio="cobros",
                respetar_destinos_manuales=True,
            )
            if not ok_mail:
                logger.error(
                    "[%s] Recibo ref=%s: correo NO enviado a %s. Error: %s.",
                    canal,
                    referencia,
                    unir_destinatarios_log(to_emails),
                    err_mail or "desconocido",
                )
            else:
                logger.info(
                    "[%s] Recibo ref=%s: correo enviado a %s.",
                    canal,
                    referencia,
                    unir_destinatarios_log(to_emails),
                )

        db_bg.commit()
    except Exception as e:
        db_bg.rollback()
        logger.exception(
            "[%s] Background recibo/correo falló (pago_id=%s): %s",
            canal,
            pago_reportado_id,
            e,
        )
    finally:
        db_bg.close()


class ValidarCedulaResponse(BaseModel):
    ok: bool
    nombre: Optional[str] = None
    """Correo enmascarado para validación visual sin exponer PII completa."""
    email_enmascarado: Optional[str] = None
    error: Optional[str] = None
    """True si esta cédula puede reportar pagos en Bolívares (Bs) en cobros/infopagos."""
    puede_reportar_bs: Optional[bool] = None
    """bcv|euro|binance según lista admin cedulas_reportar_bs; solo si puede_reportar_bs."""
    fuente_tasa_cambio_lista_bs: Optional[str] = None
    requiere_codigo: bool = False


class EnviarReporteResponse(BaseModel):
    ok: bool
    referencia_interna: Optional[str] = None
    mensaje: Optional[str] = None
    error: Optional[str] = None
    estado_reportado: Optional[str] = None
    recibo_enviado: Optional[bool] = None


def _respuesta_envio_reporte_recuperado_en_revision(
    referencia: str,
) -> EnviarReporteResponse:
    return EnviarReporteResponse(
        ok=True,
        referencia_interna=referencia,
        mensaje=(
            "Su reporte fue recibido. Una lista revisará su pago; "
            "guarde su número de referencia."
        ),
        estado_reportado="en_revision",
        recibo_enviado=None,
    )


def _marcar_reporte_en_revision_tras_fallo_post_creacion(
    pago_reportado_id: int,
    referencia: str,
    error: Exception,
) -> bool:
    """Si el INSERT ya commitió pero falló Gemini/validadores/import, no devolver error genérico."""
    db_rec = SessionLocal()
    try:
        pr_rec = db_rec.get(PagoReportado, int(pago_reportado_id))
        if pr_rec is None:
            return False
        pr_rec.estado = "en_revision"
        pr_rec.falla_validadores_manual = True
        prev = (getattr(pr_rec, "gemini_comentario", None) or "").strip()
        nota = f"Error post-proceso: {str(error)[:200]}"
        pr_rec.gemini_comentario = (f"{prev} {nota}".strip() if prev else nota)[:500]
        db_rec.commit()
        logger.warning(
            "[COBROS_PUBLIC] Reporte ref=%s id=%s marcado en_revision tras fallo post-creacion: %s",
            referencia,
            pago_reportado_id,
            error,
        )
        return True
    except Exception:
        logger.exception(
            "[COBROS_PUBLIC] No se pudo recuperar reporte ref=%s id=%s",
            referencia,
            pago_reportado_id,
        )
        try:
            db_rec.rollback()
        except Exception:
            pass
        return False
    finally:
        db_rec.close()


class EnviarReporteInfopagosResponse(BaseModel):
    """Respuesta de Infopagos. Token y recibo solo si quedo aprobado (misma politica que cobros publico)."""

    ok: bool
    referencia_interna: Optional[str] = None
    mensaje: Optional[str] = None
    error: Optional[str] = None
    recibo_descarga_token: Optional[str] = None
    pago_id: Optional[int] = None
    estado_reportado: Optional[str] = None
    aplicado_a_cuotas: Optional[str] = None
    recibo_listo: Optional[bool] = None


class ReciboInfopagosStatusResponse(BaseModel):
    ok: bool
    pago_id: int
    recibo_listo: bool
    estado_reportado: Optional[str] = None
    mensaje: Optional[str] = None


class DigitalizarComprobanteSugerencia(BaseModel):
    fecha_pago: Optional[str] = None
    institucion_financiera: str = ""
    numero_operacion: str = ""
    monto: Optional[float] = None
    moneda: str = "BS"
    cedula_pagador_en_comprobante: str = ""
    notas_modelo: str = ""


class DigitalizarComprobanteResponse(BaseModel):
    ok: bool
    error: Optional[str] = None
    sugerencia: Optional[DigitalizarComprobanteSugerencia] = None
    requiere_revision_manual: bool = False
    mensaje_revision_manual: Optional[str] = None


MAX_CEDULA_LENGTH = 20

COBROS_CODIGO_EXPIRA_MINUTES = 120
MAX_CODIGOS_COBROS_PUBLICO_POR_CEDULA = 3


class SolicitarCodigoReporteRequest(BaseModel):
    cedula: str
    email: Optional[str] = None


class SolicitarCodigoReporteResponse(BaseModel):
    ok: bool
    mensaje: Optional[str] = None
    error: Optional[str] = None
    expira_en: Optional[str] = None
    email_enmascarado: Optional[str] = None


class VerificarCodigoReporteRequest(BaseModel):
    cedula: str
    email: Optional[str] = None
    codigo: str


class VerificarCodigoReporteResponse(BaseModel):
    ok: bool
    error: Optional[str] = None
    access_token: Optional[str] = None
    expires_in: Optional[int] = None
    nombre: Optional[str] = None
    puede_reportar_bs: Optional[bool] = None
    email_enmascarado: Optional[str] = None
    fuente_tasa_cambio_lista_bs: Optional[str] = None


def _internal_staff_user(request: Request, db: Session) -> Optional[UserResponse]:
    """Usuario de personal activo dueño del Bearer, o None."""
    auth = (request.headers.get("Authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        return None
    token = auth[7:].strip()
    if not token:
        return None
    payload = decode_token(token)
    if not payload or payload.get("type") != "access" or payload.get("scope") == "finiquito":
        return None
    try:
        return staff_user_from_access_token_payload(db, payload)
    except HTTPException as e:
        if e.status_code == 401:
            return None
        raise


def _is_internal_staff_request(request: Request, db: Session) -> bool:
    """
    Solo considera "interno" a un usuario de personal activo con rol operativo o superior.
    Evita que un cliente público eleve privilegios forzando `origen=infopagos`.
    """
    user = _internal_staff_user(request, db)
    return user is not None and canonical_rol(user.rol) in ("admin", "manager", "operator")


def _cobros_public_otp_required(interno: bool) -> bool:
    """OTP cobros público: solo se omite para flujo interno autenticado."""
    if settings.COBROS_PUBLICO_OTP_DISABLED:
        return False
    return not interno


def _bool_from_form(value: Optional[str]) -> bool:
    """Normaliza flags de FormData (true/1/si/on) a bool."""
    v = (value or "").strip().lower()
    return v in ("1", "true", "t", "yes", "y", "si", "sí", "on")


def _token_bearer_only(request: Request) -> Optional[str]:
    auth = (request.headers.get("Authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        return None
    tok = auth[7:].strip()
    return tok or None


def _validar_token_recibo_infopagos(request: Request, pago_id: int) -> None:
    token_to_use = _token_bearer_only(request)
    if not token_to_use:
        raise HTTPException(
            status_code=401,
            detail="Token requerido en Authorization header.",
        )

    payload = decode_token(token_to_use)
    if not payload or payload.get("type") != "recibo_infopagos":
        raise HTTPException(status_code=401, detail="Token inválido o expirado.")

    token_pago_id = payload.get("pago_id") or payload.get("sub")
    if token_pago_id is None:
        raise HTTPException(status_code=401, detail="Token inválido.")
    try:
        token_pago_id = int(token_pago_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Token inválido.")

    if token_pago_id != int(pago_id):
        raise HTTPException(status_code=403, detail="No tiene permiso para este recibo.")


def _validar_bearer_cobros_public(request: Request, cedula_lookup: str) -> Optional[str]:
    auth = (request.headers.get("Authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        return (
            "Debe verificar su correo con el codigo enviado antes de continuar. "
            "Use el paso anterior del formulario."
        )
    token = auth[7:].strip()
    payload = decode_token(token)
    if not payload or payload.get("type") != "cobros_public":
        return "La sesion de verificacion expiro o no es valida. Solicite un nuevo codigo."
    sub = (payload.get("sub") or "").strip().replace("-", "")
    if not sub or sub != cedula_lookup:
        return "La cedula no coincide con la verificacion por correo."
    return None


def _norm_email_reporte_pub(e: str) -> str:
    return (e or "").strip().lower()


def _generar_codigo_6_reporte_pub() -> str:
    return "".join(secrets.choice(string.digits) for _ in range(6))


def _mask_nombre(nombre: str) -> str:
    """Enmascara el nombre: 'Juan Perez' -> 'Ju*** P***'."""
    partes = (nombre or "").split()
    if not partes:
        return ""
    primero = partes[0]
    out = [f"{primero[:2] if len(primero) > 2 else primero[:1]}***"]
    out.extend(f"{p[0]}***" for p in partes[1:3])
    return " ".join(out)


def _mask_email(email: str) -> str:
    """Enmascara correo: r***z@gmail.com"""
    if not email or "@" not in email:
        return "***@***"
    local, domain = email.rsplit("@", 1)
    if len(local) <= 2:
        return f"{local[0]}***@{domain}"
    return f"{local[0]}***{local[-1]}@{domain}"


@router.post("/solicitar-codigo-reporte", response_model=SolicitarCodigoReporteResponse)
def cobros_public_solicitar_codigo_reporte(
    request: Request,
    body: SolicitarCodigoReporteRequest,
    db: Session = Depends(get_db),
):
    """
    Envia un codigo de 6 digitos al correo registrado del cliente si cedula y correo coinciden
    con la base de datos y el cliente puede reportar pago en web. Respuesta generica si no aplica.
    """
    ip = get_client_ip(request)
    try:
        check_rate_limit_cobros_public_solicitar(ip)
    except HTTPException:
        raise

    cedula_raw = (body.cedula or "").strip()
    email_in = _norm_email_reporte_pub(body.email or "")
    if not cedula_raw:
        return SolicitarCodigoReporteResponse(ok=False, error="Ingrese el número de cédula.")
    if len(cedula_raw) > MAX_CEDULA_LENGTH:
        return SolicitarCodigoReporteResponse(ok=False, error="Datos invalidos.")

    result = validate_cedula(cedula_raw)
    if not result.get("valido"):
        return SolicitarCodigoReporteResponse(ok=False, error=result.get("error", "Cedula invalida."))

    valor = result.get("valor_formateado", "")
    cedula_lookup = valor.replace("-", "") if valor else ""
    if not cedula_lookup:
        return SolicitarCodigoReporteResponse(ok=False, error="Formato de cedula no reconocido.")

    check_rate_limit_identity(
        "cobros_pub_solicitar_cedula", cedula_lookup, 3600, 5,
        "Ha alcanzado el límite de códigos para esta cédula. Intente de nuevo en una hora.",
    )
    cliente = db.execute(
        select(Cliente).where(expr_cedula_normalizada_para_comparar(Cliente.cedula) == cedula_lookup)
    ).scalars().first()
    if not cliente:
        logger.info("cobros_public solicitar-codigo: cedula no registrada ip=%s", ip)
        return SolicitarCodigoReporteResponse(
            ok=False,
            error="No fue posible validar los datos. Verifique e intente nuevamente.",
        )

    destinos_reg = emails_destino_desde_objeto(cliente)
    if not destinos_reg:
        logger.info(
            "cobros_public solicitar-codigo: cliente sin email cedula_suffix=***%s",
            cedula_lookup[-4:] if len(cedula_lookup) >= 4 else "****",
        )
        return SolicitarCodigoReporteResponse(
            ok=False,
            error=MSG_ESTADO_CUENTA_SIN_EMAIL_VALIDO,
        )

    destinos = [email_in] if email_in else list(destinos_reg)
    if not email_in:
        email_in = _norm_email_reporte_pub(destinos_reg[0])
    if email_in.lower() not in {d.lower() for d in destinos_reg}:
        logger.info("cobros_public solicitar-codigo: email no coincide con BD")
        return SolicitarCodigoReporteResponse(
            ok=True,
            mensaje="Si los datos coinciden con nuestros registros, recibira un codigo en su correo.",
        )

    prestamos_aprob = cpr.prestamos_aprobados_del_cliente(db, cliente.id)
    err_pres = cpr.error_si_no_puede_reportar_en_web(
        prestamos_aprob, db=db, cliente_id=cliente.id
    )
    if err_pres:
        logger.info("cobros_public solicitar-codigo: no puede reportar web")
        return SolicitarCodigoReporteResponse(ok=False, error=err_pres)

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    activos = (
        db.execute(
            select(CobrosPublicoCodigo)
            .where(
                and_(
                    CobrosPublicoCodigo.cedula_normalizada == cedula_lookup,
                    CobrosPublicoCodigo.usado == False,
                    CobrosPublicoCodigo.expira_en > now_utc,
                )
            )
            .order_by(CobrosPublicoCodigo.creado_en.desc())
        )
        .scalars()
        .all()
    )
    if len(activos) >= MAX_CODIGOS_COBROS_PUBLICO_POR_CEDULA:
        for item in activos[MAX_CODIGOS_COBROS_PUBLICO_POR_CEDULA - 1 :]:
            db.delete(item)
        db.flush()

    codigo = _generar_codigo_6_reporte_pub()
    expira_en = now_utc + timedelta(minutes=COBROS_CODIGO_EXPIRA_MINUTES)
    row = CobrosPublicoCodigo(
        cedula_normalizada=cedula_lookup,
        email=email_in,
        codigo=codigo,
        expira_en=expira_en,
        usado=False,
        creado_en=now_utc,
    )
    db.add(row)
    db.commit()

    nombre_c = texto_cliente_para_ui(cliente.nombres) or "Cliente"
    asunto = "[RapiCredit] Codigo para reportar su pago"
    cuerpo = (
        f"Estimado(a) {nombre_c},\n\n"
        f"Su codigo para continuar en el formulario de reporte de pago es: {codigo}\n\n"
        f"Valido por {COBROS_CODIGO_EXPIRA_MINUTES} minutos. No lo comparta.\n\n"
        "Si usted no solicito este codigo, ignore este mensaje.\n\n"
        "RapiCredit"
    )

    if not get_email_activo_servicio("estado_cuenta"):
        logger.warning(
            "cobros_public solicitar-codigo: servicio email estado_cuenta desactivado, codigo no enviado"
        )
        return SolicitarCodigoReporteResponse(
            ok=False,
            error=MSG_ESTADO_CUENTA_CODIGO_NO_ENVIADO,
            expira_en=expira_en.isoformat() + "Z",
        )

    if cliente_bloqueado_portal_por_desistimiento(
        db, cedula=cedula_lookup, email=email_in
    ) and not prestamos_aprob:
        logger.info("cobros_public solicitar-codigo: bloqueo desistimiento portal")
        return SolicitarCodigoReporteResponse(
            ok=True,
            mensaje="Si los datos coinciden con nuestros registros, recibira un codigo en su correo.",
            expira_en=expira_en.isoformat() + "Z",
        )

    ok_send, err_send = send_email(
        destinos,
        asunto,
        cuerpo,
        servicio="estado_cuenta_otp",
        respetar_destinos_manuales=True,
    )
    if not ok_send:
        logger.warning("cobros_public solicitar-codigo: SMTP fallo %s", err_send)
        return SolicitarCodigoReporteResponse(
            ok=False,
            error=MSG_ESTADO_CUENTA_CODIGO_NO_ENVIADO,
            expira_en=expira_en.isoformat() + "Z",
        )

    return SolicitarCodigoReporteResponse(
        ok=True,
        mensaje="Enviamos un código de verificación a su correo registrado.",
        expira_en=expira_en.isoformat() + "Z",
        email_enmascarado=_mask_email(email_in),
    )


@router.post("/verificar-codigo-reporte", response_model=VerificarCodigoReporteResponse)
def cobros_public_verificar_codigo_reporte(
    request: Request,
    body: VerificarCodigoReporteRequest,
    db: Session = Depends(get_db),
):
    """Verifica el codigo y devuelve JWT de sesion para validar-cedula y enviar-reporte."""
    ip = get_client_ip(request)
    try:
        check_rate_limit_cobros_public_verificar(ip)
    except HTTPException:
        raise

    cedula_raw = (body.cedula or "").strip()
    email_in = _norm_email_reporte_pub(body.email or "")
    codigo = (body.codigo or "").strip()
    if not cedula_raw or not codigo:
        return VerificarCodigoReporteResponse(ok=False, error="Ingrese cédula y código.")

    result = validate_cedula(cedula_raw)
    if not result.get("valido"):
        return VerificarCodigoReporteResponse(ok=False, error=result.get("error", "Cedula invalida."))

    cedula_lookup = (result.get("valor_formateado", "") or "").replace("-", "")
    if not cedula_lookup:
        return VerificarCodigoReporteResponse(ok=False, error="Formato de cedula no reconocido.")

    check_rate_limit_identity(
        "cobros_pub_verificar_cedula", cedula_lookup, 900, 8,
        "Demasiados intentos para esta cédula. Espere 15 minutos e intente de nuevo.",
    )
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    filtros = [
        CobrosPublicoCodigo.cedula_normalizada == cedula_lookup,
        CobrosPublicoCodigo.codigo == codigo.strip(),
        CobrosPublicoCodigo.expira_en > now_utc,
        CobrosPublicoCodigo.usado == False,
    ]
    if email_in:
        filtros.append(CobrosPublicoCodigo.email == email_in)
    fila = db.execute(select(CobrosPublicoCodigo).where(and_(*filtros))).scalars().first()
    if not fila:
        return VerificarCodigoReporteResponse(
            ok=False,
            error="No fue posible validar los datos. Verifique e intente nuevamente.",
        )

    fila.usado = True
    db.commit()

    cliente = db.execute(
        select(Cliente).where(expr_cedula_normalizada_para_comparar(Cliente.cedula) == cedula_lookup)
    ).scalars().first()
    if not cliente:
        return VerificarCodigoReporteResponse(
            ok=False,
            error="No fue posible validar los datos. Verifique e intente nuevamente.",
        )

    prestamos_aprob = cpr.prestamos_aprobados_del_cliente(db, cliente.id)
    err_pres = cpr.error_si_no_puede_reportar_en_web(
        prestamos_aprob, db=db, cliente_id=cliente.id
    )
    if err_pres:
        return VerificarCodigoReporteResponse(
            ok=False,
            error="No fue posible validar los datos. Verifique e intente nuevamente.",
        )

    nombre = texto_cliente_para_ui(cliente.nombres)
    email_raw = ((fila.email or "").strip() or (cliente.email or "").strip())
    puede_bs = cedula_autorizada_para_bs(db, cedula_lookup)
    fuente_lb = (
        normalizar_fuente_tasa(obtener_fuente_tasa_lista_bs(db, cedula_lookup))
        if puede_bs
        else None
    )
    token = create_cobros_public_token(cedula_lookup, expire_minutes=COBROS_CODIGO_EXPIRA_MINUTES)

    return VerificarCodigoReporteResponse(
        ok=True,
        access_token=token,
        expires_in=COBROS_CODIGO_EXPIRA_MINUTES * 60,
        nombre=nombre,
        puede_reportar_bs=puede_bs,
        email_enmascarado=_mask_email(email_raw) if email_raw else None,
        fuente_tasa_cambio_lista_bs=fuente_lb,
    )


@router.get("/validar-cedula", response_model=ValidarCedulaResponse)
def validar_cedula_publico(
    request: Request,
    cedula: str,
    origen: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """
    Valida cédula (formato V/E/J + dígitos), existencia en clientes y un único préstamo APROBADO
    (misma regla que la importación a la tabla pagos).

    Público, sin auth. Rate limit: 30 req/min por IP. Retorna nombre y correo enmascarados si ok.
    Sin límite y con nombre completo cuando origen=infopagos y la petición es interna autenticada (staff).
    """
    ip = get_client_ip(request)
    interno = (origen or "").strip().lower() == "infopagos" and _is_internal_staff_request(
        request, db
    )
    if not interno:
        check_rate_limit_validar_cedula(ip)

    if not cedula or not cedula.strip():
        return ValidarCedulaResponse(ok=False, error="Ingrese el número de cédula.")
    if len(cedula.strip()) > MAX_CEDULA_LENGTH:
        return ValidarCedulaResponse(ok=False, error="Datos inválidos.")

    result = validate_cedula(cedula.strip())
    if not result.get("valido"):
        return ValidarCedulaResponse(ok=False, error=result.get("error", "Cédula inválida."))

    valor = result.get("valor_formateado", "")
    cedula_lookup = valor.replace("-", "") if valor else ""
    if not cedula_lookup:
        return ValidarCedulaResponse(ok=False, error="Formato de cédula no reconocido.")

    verificado = interno
    if _cobros_public_otp_required(interno):
        token_err = _validar_bearer_cobros_public(request, cedula_lookup)
        if token_err:
            return ValidarCedulaResponse(ok=False, error=token_err, requiere_codigo=True)
        verificado = True

    cliente = db.execute(
        select(Cliente).where(expr_cedula_normalizada_para_comparar(Cliente.cedula) == cedula_lookup)
    ).scalars().first()
    if not cliente:
        return ValidarCedulaResponse(ok=False, error="No fue posible validar los datos. Verifique e intente nuevamente.")

    prestamos_aprob = cpr.prestamos_aprobados_del_cliente(db, cliente.id)
    err_pres = cpr.error_si_no_puede_reportar_en_web(
        prestamos_aprob, db=db, cliente_id=cliente.id
    )
    if err_pres:
        return ValidarCedulaResponse(ok=False, error=err_pres)

    puede_bs = cedula_autorizada_para_bs(db, cedula_lookup)
    fuente_lb = (
        normalizar_fuente_tasa(obtener_fuente_tasa_lista_bs(db, cedula_lookup))
        if puede_bs
        else None
    )
    nombre = texto_cliente_para_ui(cliente.nombres)
    email = (cliente.email or "").strip()
    return ValidarCedulaResponse(
        ok=True,
        # Sin verificación, solo una referencia enmascarada del titular.
        nombre=nombre if verificado else _mask_nombre(nombre),
        email_enmascarado=_mask_email(email),
        puede_reportar_bs=puede_bs,
        fuente_tasa_cambio_lista_bs=fuente_lb,
    )


HONEYPOT_FIELD = "contact_website"


@router.post("/digitalizar-comprobante", response_model=DigitalizarComprobanteResponse)
async def digitalizar_comprobante_publico(
    request: Request,
    tipo_cedula: str = Form(...),
    numero_cedula: str = Form(...),
    comprobante: UploadFile = File(...),
):
    """
    Digitaliza el comprobante con Gemini para sugerir datos antes de confirmar el envío.
    No guarda reporte; solo devuelve sugerencias editables por el cliente.
    """
    ip = get_client_ip(request)
    check_rate_limit_validar_cedula(ip)

    cedula_input = f"{(tipo_cedula or '').strip()}{(numero_cedula or '').strip()}"
    val = validate_cedula(cedula_input)
    if not val.get("valido"):
        return DigitalizarComprobanteResponse(ok=False, error=val.get("error", "Cédula inválida."))

    cedula_lookup = (val.get("valor_formateado", "") or "").replace("-", "")
    if not cedula_lookup:
        return DigitalizarComprobanteResponse(ok=False, error="Formato de cédula no reconocido.")

    db = SessionLocal()
    try:
        if _cobros_public_otp_required(False) and not _is_internal_staff_request(request, db):
            token_err = _validar_bearer_cobros_public(request, cedula_lookup)
            if token_err:
                return DigitalizarComprobanteResponse(ok=False, error=token_err)
        cliente = db.execute(
            select(Cliente).where(expr_cedula_normalizada_para_comparar(Cliente.cedula) == cedula_lookup)
        ).scalars().first()
        if not cliente:
            return DigitalizarComprobanteResponse(ok=False, error="La cédula no está registrada.")

        prestamos_aprob = cpr.prestamos_aprobados_del_cliente(db, cliente.id)
        err_pres = cpr.error_si_no_puede_reportar_en_web(
        prestamos_aprob, db=db, cliente_id=cliente.id
    )
        if err_pres:
            return DigitalizarComprobanteResponse(ok=False, error=err_pres)
    finally:
        db.close()

    content = await comprobante.read()
    fn_comp = comprobante.filename or "comprobante"
    ctype = cpr.mime_efectivo_comprobante_web(comprobante.content_type or "", fn_comp)
    err_file, content, filename, ctype = cpr.preparar_adjunto_comprobante_para_vision(
        content,
        ctype,
        fn_comp,
        mensaje_excel_largo=False,
    )
    if err_file:
        return DigitalizarComprobanteResponse(ok=False, error=err_file)

    tipo = (tipo_cedula or "").strip().upper()[:2]
    numero = (numero_cedula or "").strip()
    ctx_ced = f"{tipo}{numero}".replace("-", "")

    gem = await extract_infopagos_campos_desde_comprobante_async(ctx_ced, content, filename)
    if not gem.get("ok"):
        msg_calidad = (
            gem.get("error")
            or "No se pudo leer el comprobante por la calidad de la imagen."
        )
        return DigitalizarComprobanteResponse(
            ok=False,
            error=(
                f"{msg_calidad} Complete los datos manualmente; "
                "al enviar, el reporte quedará en revisión manual."
            ),
            sugerencia=None,
            requiere_revision_manual=True,
            mensaje_revision_manual=drm.MSG_REVISION_MANUAL_CALIDAD,
        )

    fecha_d = gem.get("fecha_pago")
    fecha_iso = fecha_d.isoformat() if isinstance(fecha_d, date) else None
    inst = str(gem.get("institucion_financiera") or "").strip()[:100]
    num_op = str(gem.get("numero_operacion") or "").strip()[:100]
    monto = gem.get("monto")
    notas = str(gem.get("notas") or "").strip()[:300]
    sugerencia = DigitalizarComprobanteSugerencia(
        fecha_pago=fecha_iso,
        institucion_financiera=inst,
        numero_operacion=num_op,
        monto=monto,
        moneda=(gem.get("moneda") or "BS") if (gem.get("moneda") or "BS") in ("BS", "USD") else "BS",
        cedula_pagador_en_comprobante=str(gem.get("cedula_pagador_en_comprobante") or "").strip()[:30],
        notas_modelo=notas,
    )
    msg_rev = drm.digitalizacion_requiere_revision_manual(
        fecha_pago=fecha_d,
        institucion_financiera=inst,
        numero_operacion=num_op,
        monto=monto,
        notas_modelo=notas,
    )
    return DigitalizarComprobanteResponse(
        ok=True,
        error=None,
        sugerencia=sugerencia,
        requiere_revision_manual=bool(msg_rev),
        mensaje_revision_manual=msg_rev,
    )


@router.post("/enviar-reporte", response_model=EnviarReporteResponse)
async def enviar_reporte_publico(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    tipo_cedula: str = Form(...),
    numero_cedula: str = Form(...),
    fecha_pago: date = Form(...),
    institucion_financiera: str = Form(...),
    numero_operacion: str = Form(...),
    monto: float = Form(...),
    moneda: str = Form("BS"),
    comprobante: UploadFile = File(...),
    observacion: Optional[str] = Form(None),
    contact_website: Optional[str] = Form(None),
    fuente_tasa_cambio: str = Form("euro"),
    confirmacion_humana: Optional[str] = Form(None),
):
    """
    Recibe el reporte de pago del formulario público.

    Rate limit: 5 envíos/hora por IP. Honeypot anti-bot. Validación de archivo por magic bytes.
    """
    ip = get_client_ip(request)
    check_rate_limit_enviar_reporte(ip)

    if contact_website and str(contact_website).strip():
        logger.warning("[COBROS_PUBLIC] Honeypot activado desde IP %s", ip)
        return EnviarReporteResponse(ok=False, error="No se pudo procesar el envío. Intente de nuevo.")

    cedula_input = f"{tipo_cedula}{numero_cedula}"
    val = validate_cedula(cedula_input)
    if not val.get("valido"):
        return EnviarReporteResponse(ok=False, error=val.get("error", "Cédula inválida."))

    cedula_lookup = val.get("valor_formateado", "").replace("-", "")
    if _cobros_public_otp_required(False):
        token_err = _validar_bearer_cobros_public(request, cedula_lookup)
        if token_err:
            return EnviarReporteResponse(ok=False, error=token_err)

    cliente = db.execute(
        select(Cliente).where(expr_cedula_normalizada_para_comparar(Cliente.cedula) == cedula_lookup)
    ).scalars().first()
    if not cliente:
        return EnviarReporteResponse(ok=False, error="La cédula no está registrada.")

    prestamos_aprob = cpr.prestamos_aprobados_del_cliente(db, cliente.id)
    err_pres = cpr.error_si_no_puede_reportar_en_web(
        prestamos_aprob, db=db, cliente_id=cliente.id
    )
    if err_pres:
        return EnviarReporteResponse(ok=False, error=err_pres)

    err_campos, mon_norm = cpr.normalizar_y_validar_campos_formulario(
        tipo_cedula=tipo_cedula,
        numero_cedula=numero_cedula,
        institucion_financiera=institucion_financiera,
        numero_operacion=numero_operacion,
        monto=monto,
        moneda=moneda,
        observacion=observacion,
    )
    if err_campos:
        return EnviarReporteResponse(ok=False, error=err_campos)

    err_neg = cpr.validar_reglas_bs_tasa_monto_fecha(
        db,
        cedula_lookup=cedula_lookup,
        fecha_pago=fecha_pago,
        monto=monto,
        mon=mon_norm,
        fuente_tasa_cambio=fuente_tasa_cambio,
    )
    if err_neg:
        return EnviarReporteResponse(ok=False, error=err_neg)

    content = await comprobante.read()
    fn_comp = comprobante.filename or "comprobante"
    ctype = cpr.mime_efectivo_comprobante_web(comprobante.content_type or "", fn_comp)
    err_file, content, filename, ctype = cpr.preparar_adjunto_comprobante_para_vision(
        content,
        ctype,
        fn_comp,
        mensaje_excel_largo=True,
    )
    if err_file:
        return EnviarReporteResponse(ok=False, error=err_file)

    try:
        pr, referencia, err_crear = cpr.crear_pago_reportado_con_referencia_o_retry(
            db,
            content=content,
            ctype=ctype,
            filename=filename,
            cliente_nombres=(cliente.nombres or ""),
            tipo_cedula=tipo_cedula,
            numero_cedula=numero_cedula,
            fecha_pago=fecha_pago,
            institucion_financiera=institucion_financiera,
            numero_operacion=numero_operacion,
            monto=monto,
            moneda_guardar=mon_norm.moneda_guardar,
            observacion=mon_norm.observacion,
            correo_enviado_a=unir_destinatarios_log(emails_destino_desde_objeto(cliente)),
            canal_ingreso="cobros_publico",
            log_tag_duplicate="COBROS_PUBLIC",
            fuente_tasa_cambio=fuente_tasa_cambio,
        )
        if err_crear or pr is None or referencia is None:
            return EnviarReporteResponse(ok=False, error=err_crear or "No se pudo registrar el reporte.")

        form_data = {
            "fecha_pago": str(fecha_pago),
            "institucion_financiera": institucion_financiera,
            "numero_operacion": numero_operacion,
            "monto": str(monto),
            "moneda": mon_norm.moneda_guardar,
            "tipo_cedula": tipo_cedula,
            "numero_cedula": numero_cedula,
        }

        pr_id = int(pr.id)
        cliente_id = int(cliente.id)

        from app.core.config import settings as _s

        _gemini_configured = bool((getattr(_s, "GEMINI_API_KEY", None) or "").strip())
        if _gemini_configured:
            logger.info("[COBROS_PUBLIC] Usando servicio Gemini para validar comprobante ref=%s", referencia)
        else:
            logger.info("[COBROS_PUBLIC] GEMINI_API_KEY no configurado: ref=%s irá a revisión manual", referencia)

        db.close()

        gemini_coincide_exacto = "false"
        gemini_comentario: Optional[str] = None
        coincide = False
        try:
            gemini_result = await compare_form_with_image_async(form_data, content, filename)
            coincide = gemini_result.get("coincide_exacto", False)
            gemini_coincide_exacto = "true" if coincide else "false"
            gemini_comentario = gemini_result.get("comentario")
        except Exception as gemini_err:
            logger.warning(
                "[COBROS_PUBLIC] Gemini error para ref=%s tras reintentos, enviando a revisión manual: %s",
                referencia,
                str(gemini_err),
            )
            gemini_coincide_exacto = "error"
            gemini_comentario = f"Error Gemini (reintentado): {str(gemini_err)[:200]}"
            coincide = False

        confirmo_humano = _bool_from_form(confirmacion_humana)

        db_post = SessionLocal()
        try:
            pr = db_post.get(PagoReportado, pr_id)
            if pr is None:
                return EnviarReporteResponse(
                    ok=False,
                    error="No se pudo recuperar el reporte registrado. Intente de nuevo.",
                )
            cliente = db_post.get(Cliente, cliente_id)

            pr.gemini_coincide_exacto = gemini_coincide_exacto
            pr.gemini_comentario = gemini_comentario
            # OCR ilegible / confirmación humana (calidad) → cola revisión manual.
            # No borrar el comentario Gemini: sirve de evidencia a Cobros.
            es_binance = baa.es_reportado_binance(pr)
            try:
                if es_binance:
                    motivos_binance = baa.motivos_revision_manual_binance(db_post, pr)
                    baa.anotar_motivos_revision_manual_binance(pr, motivos_binance)
                    falla_validadores = bool(motivos_binance)
                else:
                    falla_validadores = reportado_falla_validadores_cobros(db_post, pr)
            except Exception as val_err:
                logger.warning(
                    "[COBROS_PUBLIC] Validadores post-Gemini ref=%s (revision manual): %s",
                    referencia,
                    val_err,
                )
                if es_binance:
                    try:
                        motivos_binance = baa.motivos_revision_manual_binance(db_post, pr)
                        baa.anotar_motivos_revision_manual_binance(pr, motivos_binance)
                        falla_validadores = bool(motivos_binance)
                    except Exception:
                        falla_validadores = True
                        baa.anotar_motivos_revision_manual_binance(
                            pr, ["No se pudo comprobar el serial Binance: revisión manual"]
                        )
                else:
                    falla_validadores = True
            if not es_binance and (
                confirmo_humano or ocr_borroso_indicado_en_texto(gemini_comentario)
            ):
                falla_validadores = True
                prev = (pr.gemini_comentario or "").strip()
                nota_calidad = drm.MSG_REVISION_MANUAL_CALIDAD
                if nota_calidad not in prev:
                    pr.gemini_comentario = (
                        f"{prev} {nota_calidad}".strip() if prev else nota_calidad
                    )[:500]
            msg_dig = drm.digitalizacion_requiere_revision_manual(
                fecha_pago=getattr(pr, "fecha_pago", None),
                institucion_financiera=getattr(pr, "institucion_financiera", None),
                numero_operacion=getattr(pr, "numero_operacion", None),
                monto=getattr(pr, "monto", None),
                notas_modelo=gemini_comentario,
            )
            if msg_dig and not es_binance:
                falla_validadores = True
            if cpr.aplicar_revision_manual_por_monto_alto_en_reportado(
                monto=monto,
                moneda_upper=mon_norm.moneda_upper,
                pr=pr,
            ):
                falla_validadores = True
            pr.estado = "en_revision" if falla_validadores else "aprobado"
            pr.falla_validadores_manual = falla_validadores
            db_post.commit()

            recibo_enviado_val = None
            # aprobado -> cartera+cascada; en_revision -> cola manual (solo cierra si
            # el comprobante ya existe en pagos). Monto > umbral fuerza en_revision.
            cpr.intentar_importar_reportado_automatico(
                db_post, pr, referencia, "COBROS_PUBLIC"
            )
            db_post.refresh(pr)
            # Cierre duro anti-limbo: aprobado sin cartera → en_revision.
            from app.services.cobros.saneamiento_aprobado_limbo import (
                asegurar_aprobado_no_queda_en_limbo,
            )

            asegurar_aprobado_no_queda_en_limbo(
                db_post, pr, referencia, "COBROS_PUBLIC"
            )
            db_post.refresh(pr)
            estado_final = (pr.estado or "").strip() or None
            if estado_final == "importado":
                pr.falla_validadores_manual = False
                if cliente is not None:
                    background_tasks.add_task(
                        _procesar_recibo_y_correo_aprobado_background,
                        int(pr.id),
                        str(referencia),
                        int(cliente.id),
                        "COBROS_PUBLIC",
                    )
            db_post.commit()

            db_post.refresh(pr)
            estado_final = (pr.estado or "").strip() or None
            if estado_final == "importado":
                mensaje_cliente = "Tu reporte de pago fue recibido exitosamente."
            else:
                mensaje_cliente = (
                    "Su reporte fue recibido. Una lista revisará su pago; "
                    "guarde su número de referencia."
                )
            return EnviarReporteResponse(
                ok=True,
                referencia_interna=referencia,
                mensaje=mensaje_cliente,
                estado_reportado=estado_final,
                recibo_enviado=recibo_enviado_val,
            )
        except Exception:
            db_post.rollback()
            raise
        finally:
            db_post.close()
    except Exception as e:
        logger.exception("[COBROS_PUBLIC] Error en enviar-reporte: %s", e)
        if (
            "pr_id" in locals()
            and "referencia" in locals()
            and pr_id
            and referencia
            and _marcar_reporte_en_revision_tras_fallo_post_creacion(
                int(pr_id), str(referencia), e
            )
        ):
            return _respuesta_envio_reporte_recuperado_en_revision(str(referencia))
        try:
            db.rollback()
        except Exception:
            pass
        return EnviarReporteResponse(
            ok=False,
            error="No se pudo procesar el reporte. Intente de nuevo o contacte por WhatsApp 424-4579934.",
        )


@router.get("/recibo-abrir.js", include_in_schema=False, name="cobros_recibo_abrir_js")
def get_recibo_abrir_js():
    js = (
        "(function(){"
        'var msg=document.getElementById("recibo-abrir-msg");'
        'var pago=document.body.getAttribute("data-pago-id")||"";'
        'var h=window.location.hash||"";'
        'if(h.charAt(0)==="#"){h=h.slice(1);}'
        'var token="";'
        'if(h.indexOf("t=")===0){token=decodeURIComponent(h.slice(2).split("&")[0]);}'
        'if(!pago||!token){if(msg){msg.textContent="Enlace inválido o incompleto.";}return;}'
        'var pdfUrl;'
        'try{pdfUrl=new URL("recibo",window.location.href);}catch(e){'
        'if(msg){msg.textContent="No se pudo preparar el enlace.";}return;}'
        'pdfUrl.searchParams.set("pago_id",pago);'
        'fetch(pdfUrl.toString(),{method:"GET",headers:{Authorization:"Bearer "+token},credentials:"same-origin"})'
        '.then(function(r){if(!r.ok){throw new Error("http_"+r.status);}return r.blob();})'
        '.then(function(blob){var u=URL.createObjectURL(blob);window.location.replace(u);})'
        '.catch(function(){if(msg){msg.textContent="No se pudo abrir el recibo. Puede haber expirado; solicite un nuevo código.";}});'
        "})();"
    )
    return Response(
        content=js,
        media_type="application/javascript; charset=utf-8",
    )


@router.get("/recibo-abrir", response_class=HTMLResponse)
def get_recibo_abrir_page(
    request: Request,
    pago_id: int = Query(..., description="ID del pago reportado"),
):
    """Abre el recibo leyendo el JWT en #t= y pidiéndolo con Authorization."""
    script_src = request.url_for("cobros_recibo_abrir_js")
    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Recibo</title>
<script defer src="{script_src}"></script>
</head>
<body data-pago-id="{pago_id}">
<p id="recibo-abrir-msg">Abriendo recibo...</p>
</body>
</html>"""
    return HTMLResponse(content=html)


@router.get("/recibo")
def get_recibo_publico(
    request: Request,
    pago_id: int = Query(..., description="ID del pago reportado"),
    db: Session = Depends(get_db),
):
    """
    Devuelve el PDF del recibo del pago reportado. Requiere token valido (emitido al verificar codigo en estado de cuenta).

    Publico, sin auth; la seguridad es el token (cedula + expiracion).

    Token debe venir en:
    - Header: Authorization: Bearer <token>
    """
    token_to_use = _token_bearer_only(request)
    if not token_to_use:
        raise HTTPException(
            status_code=401,
            detail="Token requerido en Authorization header.",
        )

    payload = decode_token(token_to_use)
    if not payload or payload.get("type") != "recibo":
        raise HTTPException(status_code=401, detail="Token invalido o expirado.")

    cedula_token = (payload.get("sub") or "").strip()
    if not cedula_token:
        raise HTTPException(status_code=401, detail="Token invalido.")

    pr = db.execute(select(PagoReportado).where(PagoReportado.id == pago_id)).scalars().first()
    if not pr:
        raise HTTPException(status_code=404, detail="Recibo no encontrado.")

    cedula_pr = (getattr(pr, "tipo_cedula", "") or "") + (getattr(pr, "numero_cedula", "") or "")
    if cedula_pr.replace("-", "") != cedula_token.replace("-", ""):
        raise HTTPException(status_code=403, detail="No tiene permiso para este recibo.")

    pdf_bytes = generar_recibo_pdf_desde_pago_reportado(db, pr)
    pr.recibo_pdf = pdf_bytes
    db.commit()
    ref = getattr(pr, "referencia_interna", "recibo") or "recibo"
    return Response(
        content=bytes(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="recibo_{ref}.pdf"'},
    )


@router.post("/infopagos/enviar-reporte", response_model=EnviarReporteInfopagosResponse)
async def enviar_reporte_infopagos(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    tipo_cedula: str = Form(...),
    numero_cedula: str = Form(...),
    fecha_pago: date = Form(...),
    institucion_financiera: str = Form(...),
    numero_operacion: str = Form(...),
    monto: float = Form(...),
    moneda: str = Form("BS"),
    comprobante: Optional[UploadFile] = File(None),
    observacion: Optional[str] = Form(None),
    contact_website: Optional[str] = Form(None),
    fuente_tasa_cambio: str = Form("euro"),
    confirmacion_humana: Optional[str] = Form(None),
    borrador_id: Optional[str] = Form(None),
    omitir_bloqueo_serial_cola: Optional[str] = Form(None),
):
    """
    Registro de pago a nombre del deudor (uso interno / personal). Misma política que enviar-reporte
    (cobros público): validación con comprobante; si coincide, aprobado, importación automática
    cuando aplique, recibo al email del deudor y token de descarga para el colaborador; si no,
    estado en revisión manual en Pagos reportados — sin recibo ni correo hasta aprobación.
    """
    staff = _internal_staff_user(request, db)
    if staff is None:
        raise HTTPException(
            status_code=401,
            detail="Acceso interno requerido para este endpoint.",
        )
    enforce_write_permission(staff.rol, request.method, request.url.path)
    ip = get_client_ip(request)
    if contact_website and str(contact_website).strip():
        logger.warning("[INFOPAGOS] Honeypot activado desde IP %s", ip)
        return EnviarReporteInfopagosResponse(ok=False, error="No se pudo procesar el envío. Intente de nuevo.")

    cedula_input = f"{tipo_cedula}{numero_cedula}"
    val = validate_cedula(cedula_input)
    if not val.get("valido"):
        return EnviarReporteInfopagosResponse(ok=False, error=val.get("error", "Cédula inválida."))

    cedula_lookup = val.get("valor_formateado", "").replace("-", "")

    cliente = db.execute(
        select(Cliente).where(expr_cedula_normalizada_para_comparar(Cliente.cedula) == cedula_lookup)
    ).scalars().first()
    if not cliente:
        return EnviarReporteInfopagosResponse(ok=False, error="La cédula no está registrada.")

    prestamos_aprob = cpr.prestamos_aprobados_del_cliente(db, cliente.id)
    err_pres = cpr.error_si_no_puede_reportar_en_web(
        prestamos_aprob, db=db, cliente_id=cliente.id
    )
    if err_pres:
        return EnviarReporteInfopagosResponse(ok=False, error=err_pres)

    err_campos, mon_norm = cpr.normalizar_y_validar_campos_formulario(
        tipo_cedula=tipo_cedula,
        numero_cedula=numero_cedula,
        institucion_financiera=institucion_financiera,
        numero_operacion=numero_operacion,
        monto=monto,
        moneda=moneda,
        observacion=observacion,
    )
    if err_campos:
        return EnviarReporteInfopagosResponse(ok=False, error=err_campos)

    err_neg = cpr.validar_reglas_bs_tasa_monto_fecha(
        db,
        cedula_lookup=cedula_lookup,
        fecha_pago=fecha_pago,
        monto=monto,
        mon=mon_norm,
        fuente_tasa_cambio=fuente_tasa_cambio,
    )
    if err_neg:
        return EnviarReporteInfopagosResponse(ok=False, error=err_neg)

    borrador_efectivo = (borrador_id or "").strip()
    comprobante_imagen_id_existente: Optional[str] = None
    omitir_bloqueo_serial_cola = _bool_from_form(omitir_bloqueo_serial_cola)
    if borrador_efectivo:
        if comprobante is not None:
            try:
                await comprobante.read()
            except Exception:
                pass
        img_reu, content, fn_comp, ctype, err_bd = ieb.cargar_borrador_y_bytes_comprobante(
            db,
            borrador_efectivo,
            cedula_lookup=cedula_lookup,
        )
        if err_bd:
            return EnviarReporteInfopagosResponse(ok=False, error=err_bd)
        # Lote Drive (borrador): no afirmar/bloquear por serial ya en cola Cobros.
        if not omitir_bloqueo_serial_cola:
            try:
                from app.models.infopagos_escaner_borrador import InfopagosEscanerBorrador
                import json as _json

                br_row = db.get(InfopagosEscanerBorrador, borrador_efectivo)
                if br_row and getattr(br_row, "payload_json", None):
                    snap_br = _json.loads(br_row.payload_json or "{}")
                    if isinstance(snap_br, dict) and snap_br.get("source") == "lote_drive":
                        omitir_bloqueo_serial_cola = True
            except Exception:
                pass
        ctype_orig = ctype
        err_file, content, filename, ctype = cpr.preparar_adjunto_comprobante_para_vision(
            content,
            ctype,
            fn_comp,
            mensaje_excel_largo=False,
        )
        if err_file:
            return EnviarReporteInfopagosResponse(ok=False, error=err_file)
        from app.services.cobros.comprobante_docx import es_mime_word

        comprobante_imagen_id_existente = (
            None if es_mime_word(ctype_orig, fn_comp) else img_reu
        )
    else:
        if comprobante is None:
            return EnviarReporteInfopagosResponse(
                ok=False,
                error="Adjunte el comprobante de pago (imagen, PDF o Word con foto del recibo).",
            )
        content = await comprobante.read()
        fn_comp = comprobante.filename or "comprobante"
        ctype = cpr.mime_efectivo_comprobante_web(comprobante.content_type or "", fn_comp)
        err_file, content, filename, ctype = cpr.preparar_adjunto_comprobante_para_vision(
            content,
            ctype,
            fn_comp,
            mensaje_excel_largo=False,
        )
        if err_file:
            return EnviarReporteInfopagosResponse(ok=False, error=err_file)

    request_started = perf_counter()
    phase_ms: dict[str, float] = {}
    confirmo_humano = False
    auto_import_result = cpr.AutoImportResultado()

    def _log_infopagos_timing(respuesta_estado: str, referencia_log: str, pr_ref: Optional[PagoReportado]) -> None:
        logger.info(
            "[INFOPAGOS_TIMING] ref=%s respuesta_estado=%s estado_modelo=%s borrador=%s confirmacion_humana=%s "
            "crear_reportado_ms=%s gemini_ms=%s validadores_ms=%s commit_estado_ms=%s "
            "marcar_borrador_ms=%s autoimport_ms=%s autoimport_lookup_ms=%s autoimport_importar_pago_ms=%s "
            "autoimport_cascada_ms=%s autoimport_commit_ms=%s cuotas_lookup_ms=%s background_task_ms=%s "
            "token_ms=%s final_commit_ms=%s total_ms=%s",
            referencia_log,
            respuesta_estado,
            (getattr(pr_ref, "estado", None) or "").strip() if pr_ref is not None else "",
            bool(borrador_efectivo),
            confirmo_humano,
            phase_ms.get("crear_reportado_ms", 0.0),
            phase_ms.get("gemini_ms", 0.0),
            phase_ms.get("validadores_ms", 0.0),
            phase_ms.get("commit_estado_ms", 0.0),
            phase_ms.get("marcar_borrador_ms", 0.0),
            phase_ms.get("autoimport_ms", 0.0),
            getattr(auto_import_result, "lookup_ms", 0.0),
            getattr(auto_import_result, "importar_pago_ms", 0.0),
            getattr(auto_import_result, "cascada_ms", 0.0),
            getattr(auto_import_result, "commit_ms", 0.0),
            phase_ms.get("cuotas_lookup_ms", 0.0),
            phase_ms.get("background_task_ms", 0.0),
            phase_ms.get("token_ms", 0.0),
            phase_ms.get("final_commit_ms", 0.0),
            _elapsed_ms(request_started),
        )

    try:
        crear_reportado_started = perf_counter()
        pr, referencia, err_crear = cpr.crear_pago_reportado_con_referencia_o_retry(
            db,
            content=content,
            ctype=ctype,
            filename=filename,
            cliente_nombres=(cliente.nombres or ""),
            tipo_cedula=tipo_cedula,
            numero_cedula=numero_cedula,
            fecha_pago=fecha_pago,
            institucion_financiera=institucion_financiera,
            numero_operacion=numero_operacion,
            monto=monto,
            moneda_guardar=mon_norm.moneda_guardar,
            observacion=mon_norm.observacion,
            correo_enviado_a=unir_destinatarios_log(emails_destino_desde_objeto(cliente)),
            canal_ingreso="infopagos",
            log_tag_duplicate="INFOPAGOS",
            fuente_tasa_cambio=fuente_tasa_cambio,
            comprobante_imagen_id_existente=comprobante_imagen_id_existente,
            bloquear_si_serial_en_proceso=not omitir_bloqueo_serial_cola,
        )
        phase_ms["crear_reportado_ms"] = _elapsed_ms(crear_reportado_started)
        if err_crear or pr is None or referencia is None:
            return EnviarReporteInfopagosResponse(ok=False, error=err_crear or "No se pudo registrar el reporte.")

        form_data = {
            "fecha_pago": str(fecha_pago),
            "institucion_financiera": institucion_financiera,
            "numero_operacion": numero_operacion,
            "monto": str(monto),
            "moneda": mon_norm.moneda_guardar,
            "tipo_cedula": tipo_cedula,
            "numero_cedula": numero_cedula,
        }

        pr_id = int(pr.id)
        cliente_id = int(cliente.id)

        from app.core.config import settings as _s

        _gemini_configured = bool((getattr(_s, "GEMINI_API_KEY", None) or "").strip())
        if _gemini_configured:
            logger.info("[INFOPAGOS] Usando servicio Gemini para validar comprobante ref=%s", referencia)
        else:
            logger.info("[INFOPAGOS] GEMINI_API_KEY no configurado: ref=%s irá a revisión manual", referencia)

        db.close()

        gemini_started = perf_counter()
        gemini_coincide_exacto = "false"
        gemini_comentario: Optional[str] = None
        try:
            gemini_result = await compare_form_with_image_async(form_data, content, filename)
            coincide = gemini_result.get("coincide_exacto", False)
            gemini_coincide_exacto = "true" if coincide else "false"
            gemini_comentario = gemini_result.get("comentario")
        except Exception as gemini_err:
            logger.warning(
                "[INFOPAGOS] Gemini error para ref=%s tras reintentos, enviando a revisión manual: %s",
                referencia,
                str(gemini_err),
            )
            gemini_coincide_exacto = "error"
            gemini_comentario = f"Error Gemini (reintentado): {str(gemini_err)[:200]}"
            coincide = False
        phase_ms["gemini_ms"] = _elapsed_ms(gemini_started)

        confirmo_humano = _bool_from_form(confirmacion_humana)

        db_post = SessionLocal()
        try:
            pr = db_post.get(PagoReportado, pr_id)
            if pr is None:
                return EnviarReporteInfopagosResponse(
                    ok=False,
                    error="No se pudo recuperar el reporte registrado. Intente de nuevo.",
                )
            cliente = db_post.get(Cliente, cliente_id)

            pr.gemini_coincide_exacto = gemini_coincide_exacto
            pr.gemini_comentario = gemini_comentario
            validadores_started = perf_counter()
            es_binance = baa.es_reportado_binance(pr)
            if es_binance:
                motivos_binance = baa.motivos_revision_manual_binance(db_post, pr)
                baa.anotar_motivos_revision_manual_binance(pr, motivos_binance)
                falla_validadores = bool(motivos_binance)
            elif confirmo_humano:
                # Escáner / calidad insuficiente: siempre cola manual (no autoconciliar).
                falla_validadores = True
                prev = (pr.gemini_comentario or "").strip()
                nota_calidad = drm.MSG_REVISION_MANUAL_CALIDAD
                if nota_calidad not in prev:
                    pr.gemini_comentario = (
                        f"{prev} {nota_calidad}".strip() if prev else nota_calidad
                    )[:500]
            else:
                falla_validadores = reportado_falla_validadores_cobros(db_post, pr)
            if not es_binance and ocr_borroso_indicado_en_texto(gemini_comentario):
                falla_validadores = True
                prev = (pr.gemini_comentario or "").strip()
                nota_calidad = drm.MSG_REVISION_MANUAL_CALIDAD
                if nota_calidad not in prev:
                    pr.gemini_comentario = (
                        f"{prev} {nota_calidad}".strip() if prev else nota_calidad
                    )[:500]
            msg_dig = drm.digitalizacion_requiere_revision_manual(
                fecha_pago=getattr(pr, "fecha_pago", None),
                institucion_financiera=getattr(pr, "institucion_financiera", None),
                numero_operacion=getattr(pr, "numero_operacion", None),
                monto=getattr(pr, "monto", None),
                notas_modelo=gemini_comentario,
            )
            if msg_dig and not es_binance:
                falla_validadores = True
            if cpr.aplicar_revision_manual_por_monto_alto_en_reportado(
                monto=monto,
                moneda_upper=mon_norm.moneda_upper,
                pr=pr,
            ):
                falla_validadores = True
            phase_ms["validadores_ms"] = _elapsed_ms(validadores_started)
            pr.estado = "en_revision" if falla_validadores else "aprobado"
            pr.falla_validadores_manual = falla_validadores
            commit_estado_started = perf_counter()
            db_post.commit()
            if falla_validadores:
                try:
                    from app.api.v1.endpoints.cobros.routes import (
                        _invalidate_cobros_listado_kpis_cache,
                    )

                    _invalidate_cobros_listado_kpis_cache()
                except Exception:
                    pass
            phase_ms["commit_estado_ms"] = _elapsed_ms(commit_estado_started)

            if borrador_efectivo:
                marcar_borrador_started = perf_counter()
                try:
                    ieb.marcar_borrador_confirmado(db_post, borrador_efectivo, int(pr.id))
                    db_post.commit()
                except Exception as mark_err:
                    logger.warning(
                        "[INFOPAGOS] Reporte OK ref=%s pero no se pudo marcar borrador %s: %s",
                        referencia,
                        borrador_efectivo,
                        mark_err,
                    )
                    try:
                        db_post.rollback()
                    except Exception:
                        pass
                phase_ms["marcar_borrador_ms"] = _elapsed_ms(marcar_borrador_started)
            else:
                phase_ms["marcar_borrador_ms"] = 0.0

            autoimport_started = perf_counter()
            auto_import_result = cpr.intentar_importar_reportado_automatico(
                db_post, pr, referencia, "INFOPAGOS"
            )
            phase_ms["autoimport_ms"] = _elapsed_ms(autoimport_started)
            db_post.refresh(pr)
            # Cierre duro anti-limbo: aprobado sin cartera → en_revision.
            from app.services.cobros.saneamiento_aprobado_limbo import (
                asegurar_aprobado_no_queda_en_limbo,
            )

            asegurar_aprobado_no_queda_en_limbo(
                db_post, pr, referencia, "INFOPAGOS"
            )
            db_post.refresh(pr)
            estado_final = (pr.estado or "").strip() or "en_revision"

            if estado_final == "importado":
                pr.falla_validadores_manual = False
                cuotas_lookup_started = perf_counter()
                if auto_import_result.pago_id:
                    cuotas_display = texto_cuotas_aplicadas_pago_id(
                        db_post, auto_import_result.pago_id
                    )
                else:
                    cuotas_display = texto_cuotas_aplicadas_pago_reportado(db_post, pr)
                phase_ms["cuotas_lookup_ms"] = _elapsed_ms(cuotas_lookup_started)
                background_started = perf_counter()
                if cliente is not None:
                    background_tasks.add_task(
                        _procesar_recibo_y_correo_aprobado_background,
                        int(pr.id),
                        str(referencia),
                        int(cliente.id),
                        "INFOPAGOS",
                    )
                phase_ms["background_task_ms"] = _elapsed_ms(background_started)
                token_started = perf_counter()
                recibo_token = create_recibo_infopagos_token(pr.id, expire_hours=2)
                phase_ms["token_ms"] = _elapsed_ms(token_started)
                final_commit_started = perf_counter()
                db_post.commit()
                phase_ms["final_commit_ms"] = _elapsed_ms(final_commit_started)
                _log_infopagos_timing("importado", referencia, pr)
                return EnviarReporteInfopagosResponse(
                    ok=True,
                    referencia_interna=referencia,
                    mensaje="Pago registrado. El recibo se está generando y enviando al correo del deudor. Puede descargarlo aquí cuando esté listo.",
                    recibo_descarga_token=recibo_token,
                    pago_id=pr.id,
                    aplicado_a_cuotas=(cuotas_display or "").strip()
                    or RECIBO_TEXTO_CUOTA_EN_REVISION_CLIENTE,
                    estado_reportado="importado",
                    recibo_listo=False,
                )

            db_post.commit()
            _log_infopagos_timing("en_revision", referencia, pr)
            cargado = estado_final == "importado" or bool(auto_import_result.pago_id)
            return EnviarReporteInfopagosResponse(
                ok=True,
                referencia_interna=referencia,
                mensaje=(
                    "Reporte recibido y cargado a cartera como pago pendiente de aplicar a cuotas. "
                    "Una lista revisará su pago; no se envía recibo al deudor hasta confirmación."
                    if cargado
                    else (
                        "Reporte recibido. Una lista revisará su pago "
                        "(datos incompletos o validadores). No se envía recibo al deudor."
                    )
                ),
                recibo_descarga_token=None,
                pago_id=pr.id if cargado else None,
                aplicado_a_cuotas=None,
                estado_reportado=estado_final if estado_final != "aprobado" else "en_revision",
                recibo_listo=None,
            )
        except Exception:
            db_post.rollback()
            raise
        finally:
            db_post.close()
    except Exception as e:
        logger.exception("[INFOPAGOS] Error en enviar-reporte: %s", e)
        if (
            "pr_id" in locals()
            and "referencia" in locals()
            and pr_id
            and referencia
            and _marcar_reporte_en_revision_tras_fallo_post_creacion(
                int(pr_id), str(referencia), e
            )
        ):
            return EnviarReporteInfopagosResponse(
                ok=True,
                referencia_interna=str(referencia),
                mensaje=(
                    "Reporte recibido. Una lista revisará su pago "
                    "(proceso incompleto); no se envía recibo al deudor."
                ),
                recibo_descarga_token=None,
                pago_id=None,
                aplicado_a_cuotas=None,
                estado_reportado="en_revision",
                recibo_listo=None,
            )
        try:
            db.rollback()
        except Exception:
            pass
        return EnviarReporteInfopagosResponse(
            ok=False,
            error="No se pudo procesar el reporte. Intente de nuevo o contacte por WhatsApp 424-4579934.",
        )


@router.get("/infopagos/recibo")
def get_recibo_infopagos(
    request: Request,
    pago_id: int = Query(..., description="ID del pago reportado"),
    db: Session = Depends(get_db),
):
    """
    Devuelve el PDF del recibo del pago registrado por Infopagos. Requiere el token devuelto
    en la respuesta de enviar-reporte (válido 2 horas) para que el colaborador descargue el recibo.

    Token debe venir en:
    - Header: Authorization: Bearer <token>
    """
    _validar_token_recibo_infopagos(request, pago_id)

    pr = db.execute(select(PagoReportado).where(PagoReportado.id == pago_id)).scalars().first()
    if not pr:
        raise HTTPException(status_code=404, detail="Recibo no encontrado.")

    pdf_bytes = generar_recibo_pdf_desde_pago_reportado(db, pr)
    pr.recibo_pdf = pdf_bytes
    db.commit()
    ref = getattr(pr, "referencia_interna", "recibo") or "recibo"
    return Response(
        content=bytes(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="recibo_{ref}.pdf"'},
    )


@router.get("/infopagos/recibo-status", response_model=ReciboInfopagosStatusResponse)
def get_recibo_infopagos_status(
    request: Request,
    pago_id: int = Query(..., description="ID del pago reportado"),
    db: Session = Depends(get_db),
):
    """
    Estado liviano para polling de UI:
    - `recibo_listo=true` cuando `recibo_pdf` ya está persistido.
    """
    _validar_token_recibo_infopagos(request, pago_id)

    pr = db.execute(select(PagoReportado).where(PagoReportado.id == pago_id)).scalars().first()
    if not pr:
        raise HTTPException(status_code=404, detail="Pago no encontrado.")

    listo = bool(getattr(pr, "recibo_pdf", None))
    estado = (getattr(pr, "estado", "") or "").strip() or None
    msg = "Recibo listo para descarga." if listo else "Procesando recibo en segundo plano."
    return ReciboInfopagosStatusResponse(
        ok=True,
        pago_id=int(pago_id),
        recibo_listo=listo,
        estado_reportado=estado,
        mensaje=msg,
    )
