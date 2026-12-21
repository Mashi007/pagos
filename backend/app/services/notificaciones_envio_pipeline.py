"""
Núcleo de envío de notificaciones por ítem (email, adjuntos, paquete estricto).

Extraído de ``notificaciones_tabs.routes`` para mantener routers como delegación fina
y facilitar pruebas unitarias sobre el pipeline sin montar FastAPI.
"""
import logging
import time as time_mod
from datetime import date, datetime, time as dt_time, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import select

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.email import (
    SmtpLoteSession,
    cuerpo_parece_html,
    es_limite_diario_gmail,
    send_email,
)
from app.core.email_config_holder import sync_from_db as sync_email_config_from_db
from app.api.v1.endpoints.notificaciones.routes import (
    build_contexto_cobranza_para_item,
    contexto_cobranza_aplica_a_prestamo,
    get_plantilla_asunto_cuerpo,
    plantilla_usa_variables_cobranza,
)
from app.models.plantilla_notificacion import PlantillaNotificacion
from app.models.envio_notificacion import EnvioNotificacion
from app.services.envio_notificacion_snapshot import persistir_snapshot_envio_notificacion
from app.services.notificaciones_envios_store import (
    TIPOS_NOTIFICACION_ELIMINADOS,
    coerce_modo_pruebas_notificaciones,
)
from app.services.notificaciones_exclusion_desistimiento import (
    item_bloqueado_para_envio_notificacion,
)
from app.services.notificaciones_dedup_segmentos import (
    clientes_en_regla_dia_siguiente,
    clientes_en_regla_prejudicial,
    item_excluido_por_dia_siguiente_en_envio,
    item_excluido_por_prejudicial_en_envio,
    item_excluido_por_cobranzas_excel_en_envio,
    item_excluido_por_cuotas_4_mas_en_envio,
)
from app.services.carta_cobranza_pdf import generar_carta_cobranza_pdf
from app.services.adjunto_fijo_cobranza import get_adjunto_fijo_cobranza_bytes, get_adjuntos_fijos_por_caso
from app.services.notificacion_service import (
    alinear_items_contacto_titular_prestamo,
    item_sigue_elegible_mora_para_envio,
)
from app.utils.cliente_emails import (
    lista_correo_principal_para_notificaciones,
    unir_destinatarios_log,
)
from app.services.notificacion_logging import (
    log_envio_inicio,
    log_envio_config,
    log_envio_contexto_cobranza,
    log_envio_adjuntos,
    log_envio_paquete_incompleto,
    log_envio_email,
    log_envio_persistencia,
    log_envio_resumen,
    log_envio_fallo,
)

logger = logging.getLogger(__name__)
# Mapeo tipo config (PAGO_5_DIAS_ANTES, etc.) a tipo_tab para estad�sticas/rebotados (solo los 5 que muestra la UI)
_CONFIG_TIPO_TO_TAB = {
    "PAGO_5_DIAS_ANTES": "dias_5",
    "PAGO_3_DIAS_ANTES": "dias_3",
    "PAGO_1_DIA_ANTES": "dias_1",
    "PAGO_2_DIAS_ANTES_PENDIENTE": "d_2_antes_vencimiento",
    "PAGO_DIA_0": "hoy",
    "PAGO_1_DIA_ATRASADO": "dias_1_retraso",
    "PAGO_10_DIAS_ATRASADO": "dias_10_retraso",
    "PREJUDICIAL": "prejudicial",
    "COBRANZAS_EXCEL": "cobranzas",
    "CUOTAS_4_MAS": "cuotas_4_mas",
    "MASIVOS": "masivos",
    "ESTADO_CUENTA": "estado_cuenta",
}

# Textos por defecto si no hay plantilla en BD (PAGO_2_DIAS_ANTES_PENDIENTE / 3 dias antes).
# Variables: {nombre}, {fecha_vencimiento_display} (tambien {{nombre}}, {{fecha_vencimiento_display}} en plantillas guardadas).
ASUNTO_DEFAULT_PAGO_2_DIAS_ANTES_PENDIENTE = (
    "Recordatorio: pr\u00f3ximo vencimiento de tu cuota - Rapicredit"
)
CUERPO_DEFAULT_PAGO_2_DIAS_ANTES_PENDIENTE = (
    "Hola, {nombre}.\n\n"
    "Esperamos que est\u00e9s muy bien. Te escribimos para recordarte que el pago de tu pr\u00f3xima cuota "
    "vence el {fecha_vencimiento_display}.\n\n"
    "Mantener tus pagos al d\u00eda te permite seguir disfrutando de nuestros beneficios. Si deseas "
    "verificar el monto exacto a pagar, puedes revisarlo en el siguiente enlace:\n\n"
    "\U0001f449 Consulta tu Estado de Cuenta aqu\u00ed: https://rapicredit.onrender.com/pagos/rapicredit-estadocuenta\n\n"
    "\u00bfTienes alguna duda?\n"
    "Si necesitas ayuda o quieres aclarar algo, estamos a tu disposici\u00f3n por WhatsApp:\n\n"
    "N\u00famero: +58 424-4579934\n\n"
    "Chat directo: https://wa.me/584244579934\n\n"
    "Nota sobre la actualizaci\u00f3n de tu pago:\n"
    "Recuerde que el tiempo de actualizaci\u00f3n de su estado de cuenta depende de:\n\n"
    "\U0001f680 Portal de pagos (sistema autom\u00e1tico):\n"
    "Su pago se reflejar\u00e1 en 24 horas.\n"
    "Reporte aqu\u00ed: https://rapicredit.onrender.com/pagos/rapicredit-cobros\n"
)


def _tipo_tab_para_persistencia(tipo_config: str) -> str | None:
    """Devuelve tipo_tab (dias_5, hoy, etc.) si se debe persistir para estadisticas/rebotados."""
    return _CONFIG_TIPO_TO_TAB.get(tipo_config)


# «2 Cuotas y más» (PREJUDICIAL): un envio exitoso en cualquiera de estos tabs
# bloquea reenvio en todos (incluye legacy cobranzas / 4+).
_TABS_GRUPO_2_CUOTAS_Y_MAS = frozenset({"prejudicial", "cobranzas", "cuotas_4_mas"})


def _tabs_equivalentes_ya_enviado(tipo_tab: str) -> Set[str]:
    """Tabs que comparten historial de 'ya enviado' (regla especial 2 cuotas y mas)."""
    tt = (tipo_tab or "").strip()
    if tt in _TABS_GRUPO_2_CUOTAS_Y_MAS:
        return set(_TABS_GRUPO_2_CUOTAS_Y_MAS)
    return {tt} if tt else set()


# 1 Cuota, 3 días antes y día siguiente al vencimiento: reenviar al mismo email.
# El tope es el cupo Gmail (no el “ya enviado hoy”).
_TABS_REENVIO_MISMO_EMAIL = frozenset(
    {
        "dias_10_retraso",
        "d_2_antes_vencimiento",
        "dias_1_retraso",
    }
)


def _tab_permite_reenvio_mismo_email(tipo_tab: str) -> bool:
    """True si el caso puede reenviarse al mismo email (tope = cupo Gmail)."""
    return (tipo_tab or "").strip() in _TABS_REENVIO_MISMO_EMAIL


def _expand_tabs_consulta_ya_enviado(tipo_tabs: Set[str]) -> Set[str]:
    out: Set[str] = set()
    for tt in tipo_tabs:
        out |= _tabs_equivalentes_ya_enviado(tt)
    return out


def _sets_ya_enviados_exito(
    db: Session,
    tipo_tabs: Set[str],
    *,
    desde_fecha_negocio: Optional[date] = None,
) -> tuple[dict[str, set[int]], dict[str, set[str]]]:
    """
    prestamo_id y cedula con envio exitoso por tipo_tab desde una fecha de negocio.

    Regla de producto: no reenviar el mismo dia (America/Caracas) si ya hubo
    exito (excepto 1 Cuota, 3 días antes y día siguiente al vencimiento:
    sí se puede reenviar al mismo email; el tope es el cupo Gmail). Si
    `desde_fecha_negocio` es None, usa hoy_negocio(). En reanudacion de lote
    (cupo Gmail) se pasa la fecha de inicio del lote para no repetir lo ya
    enviado en esa ventana multi-dia.

    `fecha_envio` en BD es naive en zona de negocio (Caracas).

    Regla especial «2 Cuotas y mas»: tabs prejudicial/cobranzas/cuotas_4_mas
    comparten la ventana (un OK en cualquiera omite los demas en ese rango).
    """
    from app.services.cuota_estado import hoy_negocio

    desde = desde_fecha_negocio or hoy_negocio()
    inicio_dt = datetime.combine(desde, dt_time.min)
    por_pid: dict[str, set[int]] = {tt: set() for tt in tipo_tabs}
    por_ced: dict[str, set[str]] = {tt: set() for tt in tipo_tabs}
    if db is None or not tipo_tabs:
        return por_pid, por_ced
    tabs_query = _expand_tabs_consulta_ya_enviado(tipo_tabs)
    # Incluir buckets de aliases aunque no esten en el lote (para union al omitir).
    for tt in tabs_query:
        por_pid.setdefault(tt, set())
        por_ced.setdefault(tt, set())
    stmt = select(
        EnvioNotificacion.tipo_tab,
        EnvioNotificacion.prestamo_id,
        EnvioNotificacion.cedula,
    ).where(
        EnvioNotificacion.exito.is_(True),
        EnvioNotificacion.tipo_tab.in_(list(tabs_query)),
        EnvioNotificacion.fecha_envio >= inicio_dt,
    )
    for tab, pid, ced in db.execute(stmt).all():
        tt = str(tab or "").strip()
        if tt not in por_pid:
            continue
        if pid is not None:
            try:
                por_pid[tt].add(int(pid))
            except (TypeError, ValueError):
                pass
        c = (str(ced).strip() if ced is not None else "")
        if c:
            por_ced[tt].add(c)
            # variante lower por si historico guarda distinta capitalizacion
            por_ced[tt].add(c.lower())
    return por_pid, por_ced


def _sets_ya_enviados_exito_hoy(
    db: Session,
    tipo_tabs: Set[str],
    *,
    desde_fecha_negocio: Optional[date] = None,
) -> tuple[dict[str, set[int]], dict[str, set[str]]]:
    """Alias: omite exitos desde la fecha de negocio (default: hoy Caracas)."""
    return _sets_ya_enviados_exito(
        db, tipo_tabs, desde_fecha_negocio=desde_fecha_negocio
    )


def _ya_enviado_en_sets(
    tipo_tab: str,
    prestamo_id: Any,
    cedula: str,
    ya_pid: dict[str, set[int]],
    ya_ced: dict[str, set[str]],
) -> bool:
    """True si hay exito previo en este tab o en aliases («2 Cuotas y mas»)."""
    equiv = _tabs_equivalentes_ya_enviado(tipo_tab)
    if not equiv:
        return False
    if prestamo_id is not None:
        try:
            pid_i = int(prestamo_id)
        except (TypeError, ValueError):
            pid_i = None
        if pid_i is not None:
            for tt in equiv:
                if pid_i in ya_pid.get(tt, set()):
                    return True
    ced = (cedula or "").strip()
    if ced:
        ced_l = ced.lower()
        for tt in equiv:
            bucket = ya_ced.get(tt, set())
            if ced in bucket or ced_l in bucket:
                return True
    return False


def _marcar_enviado_en_sets(
    tipo_tab: str,
    prestamo_id: Any,
    cedula: str,
    ya_pid: dict[str, set[int]],
    ya_ced: dict[str, set[str]],
) -> None:
    """Actualiza sets en memoria tras SMTP OK (evita doble envio en el mismo lote)."""
    equiv = _tabs_equivalentes_ya_enviado(tipo_tab) or {
        (tipo_tab or "").strip()
    }
    pid_i = None
    if prestamo_id is not None:
        try:
            pid_i = int(prestamo_id)
        except (TypeError, ValueError):
            pid_i = None
    ced = (cedula or "").strip()
    for tt in equiv:
        if not tt:
            continue
        ya_pid.setdefault(tt, set())
        ya_ced.setdefault(tt, set())
        if pid_i is not None:
            ya_pid[tt].add(pid_i)
        if ced:
            ya_ced[tt].add(ced)
            ya_ced[tt].add(ced.lower())




NOMBRE_PDF_CARTA_VARIABLE = "Carta_Cobranza.pdf"


def _tipo_dos_dias_antes_solo_correo(tipo: str) -> bool:
    """True para «3 dias antes»: envio de correo sin paquete cobranza obligatorio (plantilla opcional en BD)."""
    return tipo == "PAGO_2_DIAS_ANTES_PENDIENTE"


def _tipo_solo_html_sin_pdf(tipo: str) -> bool:
    """True para PREJUDICIAL / COBRANZAS_EXCEL / CUOTAS_4_MAS: solo HTML/texto, sin PDF.

    Tipos independientes entre si; comparten unicamente la politica sin-PDF.
    """
    return tipo in ("PREJUDICIAL", "COBRANZAS_EXCEL", "CUOTAS_4_MAS")


def _tipo_prejudicial_solo_html(tipo: str) -> bool:
    """Alias historico; preferir _tipo_solo_html_sin_pdf."""
    return _tipo_solo_html_sin_pdf(tipo)


def _tipo_menor_60_solo_pdf_fijo(tipo: str) -> bool:
    """
    True para PAGO_10_DIAS_ATRASADO («menor a 60 días»):
    sin Carta_Cobranza.pdf; sí PDF(s) fijo(s) del caso dias_10_retraso.
    """
    return tipo == "PAGO_10_DIAS_ATRASADO"


# Legacy (ya no se usa como To): PREJUDICIAL envia al cliente + CCO global.
EMAIL_PRUEBA_PREJUDICIAL = "notificaciones@rapicreditca.com"  # legacy; To real = cliente / CCO


def _merge_bcc_tipo(tipo_cfg: dict) -> List[str]:
    """Siempre BCC solo itmaster@ en notificaciones (UI CCO se ignora si trae otros)."""
    return ["itmaster@rapicreditca.com"]


def _tipo_sin_paquete_pdf_obligatorio(tipo: str) -> bool:
    """Tipos que no exigen Carta_Cobranza ni PDF fijo en modo paquete estricto."""
    return (
        tipo == "MASIVOS"
        or _tipo_dos_dias_antes_solo_correo(tipo)
        or _tipo_solo_html_sin_pdf(tipo)
    )


def _cfg_incluir_pdf_anexo(tipo_cfg: dict) -> bool:
    """
    Pestaña 2 (PDF carta): activo por defecto, igual que ConfiguracionNotificaciones.tsx
    (incluir_pdf_anexo !== false). Si la clave falta en JSON antiguo, antes el backend usaba
    False y no adjuntaba ni en modo estricto bloqueaba el envío.
    """
    if not isinstance(tipo_cfg, dict):
        return True
    if "incluir_pdf_anexo" not in tipo_cfg:
        return True
    v = tipo_cfg["incluir_pdf_anexo"]
    if v is None or v is True:
        return True
    if v is False:
        return False
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("0", "false", "no", "off", ""):
            return False
        if s in ("1", "true", "yes", "si", "sí"):
            return True
        return bool(s)
    return bool(v)


def _parse_plantilla_id_desde_config(raw) -> Optional[int]:
    """Acepta int, str '42', float desde JSON; None si inválido."""
    if raw is None or raw == "":
        return None
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def _bytes_son_pdf_valido(data: Optional[bytes]) -> bool:
    if not data or len(data) < 4:
        return False
    return data[:4] == b"%PDF"


def _validar_plantilla_email_estricta(db, plantilla_id: Optional[int]) -> tuple[bool, str]:
    """Exige plantilla en BD, activa, con asunto y cuerpo no vacios."""
    if not plantilla_id:
        return False, "sin_plantilla_id"
    p = db.get(PlantillaNotificacion, plantilla_id)
    if not p or not p.activa:
        return False, "plantilla_inactiva_o_ausente"
    if not (p.asunto or "").strip() or not (p.cuerpo or "").strip():
        return False, "plantilla_asunto_o_cuerpo_vacio"
    return True, ""


def _adjuntos_cumplen_paquete_completo(
    attachments: Optional[List[Tuple[str, bytes]]],
    *,
    exigir_carta: bool = True,
    exigir_pdf_fijo: bool = False,
) -> tuple[bool, str]:
    """
    Valida adjuntos del paquete.
    - exigir_carta: Carta_Cobranza.pdf valido (mora dia siguiente, etc.).
    - exigir_pdf_fijo: al menos un PDF distinto de la carta (menor a 60 dias).
    """
    if exigir_carta:
        if not attachments:
            return False, "sin_adjuntos"
        carta: Optional[bytes] = None
        for nombre, data in attachments:
            if nombre == NOMBRE_PDF_CARTA_VARIABLE:
                carta = data
        if not _bytes_son_pdf_valido(carta):
            return False, "falta_pdf_variable_o_invalido"
    if exigir_pdf_fijo:
        if not attachments:
            return False, "falta_pdf_fijo_o_invalido"
        tiene_fijo = False
        for nombre, data in attachments:
            if nombre == NOMBRE_PDF_CARTA_VARIABLE:
                continue
            if _bytes_son_pdf_valido(data):
                tiene_fijo = True
                break
        if not tiene_fijo:
            return False, "falta_pdf_fijo_o_invalido"
    return True, ""


def _flags_adjuntos_envio(tipo: str, tipo_cfg: dict, paquete_estricto: bool) -> tuple[bool, bool]:
    """
    Devuelve (incluir_pdf_anexo / Carta_Cobranza, incluir_adjuntos_fijos).
    """
    if _tipo_solo_html_sin_pdf(tipo):
        return False, False
    if _tipo_menor_60_solo_pdf_fijo(tipo):
        # Menor a 60: nunca carta; siempre PDF fijo del caso.
        return False, True
    if tipo == "MASIVOS":
        return False, tipo_cfg.get("incluir_adjuntos_fijos", True) is not False
    if paquete_estricto:
        if _tipo_dos_dias_antes_solo_correo(tipo):
            return (
                _cfg_incluir_pdf_anexo(tipo_cfg),
                tipo_cfg.get("incluir_adjuntos_fijos", True) is not False,
            )
        return True, True
    return (
        _cfg_incluir_pdf_anexo(tipo_cfg),
        tipo_cfg.get("incluir_adjuntos_fijos", True) is not False,
    )


def _enviar_correos_items(
    items: List[dict],
    asunto_base: str,
    cuerpo_base: str,
    config_envios: dict,
    get_tipo_for_item: Callable[[dict], str],
    db,
    forzar_destinos_prueba: Optional[List[str]] = None,
    fecha_referencia: Optional[date] = None,
    on_progress: Optional[Callable[[dict], None]] = None,
    omitir_exitos_desde: Optional[date] = None,
) -> dict:
    """
    Envia por email por cada item.

    Modo pruebas: todos los envíos van al email de pruebas; plantillas y PDF usan datos reales.
    Modo producción: envío al correo de cada cliente; plantillas y PDF con datos reales.

    Con NOTIFICACIONES_PAQUETE_ESTRICTO=True (defecto): no se envia correo sin
    plantilla email activa y PDF Carta_Cobranza valido (salvo PAGO_2_DIAS_ANTES_PENDIENTE: solo correo).
    Desactivar solo en emergencia vía .env (NOTIFICACIONES_PAQUETE_ESTRICTO=false).
    """
    if forzar_destinos_prueba is not None:
        if len(items) != 1:
            raise ValueError("forzar_destinos_prueba requiere exactamente un item")
    sync_email_config_from_db()
    modo_pruebas = coerce_modo_pruebas_notificaciones(config_envios.get("modo_pruebas"))
    paquete_estricto = bool(getattr(settings, "NOTIFICACIONES_PAQUETE_ESTRICTO", True))
    log_envio_inicio(len(items), "batch", modo_pruebas=modo_pruebas)
    email_pruebas = (config_envios.get("email_pruebas") or "").strip()
    if email_pruebas.lower() == "itmaster@rapicreditca.com":
        logger.warning(
            "[notif_envio] email_pruebas=itmaster@ ignorado; se enviara al cliente + CCO cobranza/notificaciones"
        )
        email_pruebas = ""
    usar_solo_pruebas = bool(
        modo_pruebas and email_pruebas and "@" in email_pruebas
    )
    # Fail-closed: modo pruebas ON sin destino valido no debe caer a To cliente.
    # forzar_destinos_prueba (prueba de paquete) sigue permitido.
    bloqueo_pruebas_sin_email = bool(
        modo_pruebas
        and not usar_solo_pruebas
        and forzar_destinos_prueba is None
    )
    if bloqueo_pruebas_sin_email:
        logger.error(
            "[notif_envio] modo_pruebas activo sin email_pruebas valido; "
            "lote abortado (fail-closed; no se envia a clientes reales)"
        )
        return {
            "enviados": 0,
            "sin_email": 0,
            "fallidos": 0,
            "omitidos_config": 0,
            "omitidos_desistimiento": 0,
            "omitidos_paquete_incompleto": 0,
            "omitidos_ya_enviado": 0,
            "omitidos_ya_pagado": 0,
            "procesados": 0,
            "pausado_limite_gmail": False,
            "cancelado_usuario": False,
            "motivo_pausa": "modo_pruebas_sin_email_pruebas",
            "total_en_lista": len(items),
        }
    # Solo filas de criterio (PAGO_*, PREJUDICIAL, MASIVOS, COBRANZA, …); no contar cron ni masivos_campanas.
    _keys_no_fila_envio = frozenset(
        {
            "modo_pruebas",
            "email_pruebas",
            "emails_pruebas",
            "masivos_campanas",
            "cron_envio_pago_2_dias_antes",
        }
    )
    habilitados = sum(
        1
        for k, v in config_envios.items()
        if k not in _keys_no_fila_envio
        and isinstance(v, dict)
        and v.get("habilitado", True) is not False
    )
    log_envio_config(modo_pruebas, bool(email_pruebas and "@" in email_pruebas), habilitados)
    if habilitados == 0:
        logger.warning(
            "[notif_envio_config] Ningún tipo de notificación está habilitado. "
            "Habilite al menos uno en Configuración > Notificaciones > Envíos (por caso: Faltan 5 días, Hoy vence, etc.) "
            "para que se envíen correos; si no, todos los ítems se omiten (omitidos_config)."
        )

    enviados = 0
    sin_email = 0
    fallidos = 0
    omitidos_config = 0
    omitidos_paquete_incompleto = 0
    omitidos_desistimiento = 0
    omitidos_ya_enviado = 0
    omitidos_ya_pagado = 0
    persistidos_ok = 0
    correlativos_en_batch = {}
    total_items = len(items)
    pausado_limite_gmail = False
    cancelado_usuario = False
    motivo_pausa = None
    ultimo_procesado = 0
    tabs_lote: Set[str] = set()
    for _it0 in items:
        _tt0 = _tipo_tab_para_persistencia(get_tipo_for_item(_it0))
        if _tt0:
            tabs_lote.add(_tt0)
    ya_pid, ya_ced = (
        _sets_ya_enviados_exito(
            db, tabs_lote, desde_fecha_negocio=omitir_exitos_desde
        )
        if db is not None
        else ({}, {})
    )
    # Para logs: ventana efectiva (None => hoy Caracas dentro de _sets).
    _ventana_omitir = omitir_exitos_desde
    if _ventana_omitir is None and db is not None:
        from app.services.cuota_estado import hoy_negocio as _hoy_n

        _ventana_omitir = _hoy_n()

    def _report_progress(procesados: int, en_curso: int = 0) -> None:
        if not on_progress:
            return
        try:
            on_progress(
                {
                    "procesados": int(procesados),
                    "total_en_lista": int(total_items),
                    "enviados": int(enviados),
                    "fallidos": int(fallidos),
                    "sin_email": int(sin_email),
                    "omitidos_config": int(omitidos_config),
                    "omitidos_paquete_incompleto": int(omitidos_paquete_incompleto),
                    "omitidos_desistimiento": int(omitidos_desistimiento),
                    "omitidos_ya_enviado": int(omitidos_ya_enviado),
                    "omitidos_ya_pagado": int(omitidos_ya_pagado),
                    "en_curso": int(en_curso),
                }
            )
        except Exception:
            logger.debug("[notif_envio] on_progress fallo", exc_info=True)

    _report_progress(0)
    if db:
        alinear_items_contacto_titular_prestamo(db, items)
    # Dia siguiente no recorta 2 Cuotas ni 1 Cuota; 2 Cuotas si recorta 1 Cuota.
    # Legacy COBRANZAS/CUOTAS_4_MAS: tipes excluidos vacios; no consultar hot-path.
    from app.services.notificaciones_dedup_segmentos import (
        TIPOS_EXCLUIDOS_SI_COBRANZAS_EXCEL,
        TIPOS_EXCLUIDOS_SI_CUOTAS_4_MAS,
    )

    claves_dia: tuple = (set(), set())
    claves_prej: tuple = (set(), set())
    claves_cobex: tuple = (set(), set())
    claves_c4mas: tuple = (set(), set())
    if db is not None:
        try:
            claves_dia = clientes_en_regla_dia_siguiente(db, fecha_referencia)
        except Exception:
            logger.exception(
                "[notif_dedup] fallo consulta dia siguiente; abortando lote (fail-closed)"
            )
            raise
        try:
            claves_prej = clientes_en_regla_prejudicial(db, fecha_referencia)
        except Exception:
            logger.exception(
                "[notif_dedup] fallo consulta 2 Cuotas; abortando lote (fail-closed)"
            )
            raise
        if TIPOS_EXCLUIDOS_SI_COBRANZAS_EXCEL:
            try:
                from app.services.notificaciones_cobranzas_excel import (
                    clientes_en_regla_cobranzas_excel,
                )
                claves_cobex = clientes_en_regla_cobranzas_excel(db, fecha_referencia)
            except Exception:
                logger.exception(
                    "[notif_dedup] fallo consulta Cobranzas Excel; abortando lote (fail-closed)"
                )
                raise
        if TIPOS_EXCLUIDOS_SI_CUOTAS_4_MAS:
            try:
                from app.services.notificaciones_cuotas_4_mas import (
                    clientes_en_regla_cuotas_4_mas,
                )
                claves_c4mas = clientes_en_regla_cuotas_4_mas(db, fecha_referencia)
            except Exception:
                logger.exception(
                    "[notif_dedup] fallo consulta CUOTAS_4_MAS; abortando lote (fail-closed)"
                )
                raise
    with SmtpLoteSession() as smtp_lote:
        for idx, item in enumerate(items):

            if db is not None:
                try:
                    from app.services.notificaciones_envio_cancel import (
                        cancelacion_lote_activa,
                    )

                    if cancelacion_lote_activa(db):
                        cancelado_usuario = True
                        motivo_pausa = "cancelado_por_usuario"
                        logger.warning(
                            "[notif_envio] lote cancelado por usuario en item idx=%s/%s",
                            idx,
                            total_items,
                        )
                        break
                except Exception:
                    logger.debug("[notif_envio] check cancel fallo", exc_info=True)
            # Marca el item en curso antes del PDF/SMTP: si no, la barra queda en 0
            # hasta que termina el primer correo (y en un lote de 1, hasta el final).
            _report_progress(idx, en_curso=idx + 1)
            item_id_log = item.get("cedula") or str(item.get("prestamo_id") or idx)
            tipo = get_tipo_for_item(item)
            cid = item.get("cliente_id")
            if db:
                bloqueado, motivo_estado = item_bloqueado_para_envio_notificacion(db, item)
                if bloqueado:
                    logger.info(
                        "[notif_excl_estado] Omitido cliente_id=%s prestamo_id=%s item=%s tipo=%s "
                        "(estado bloqueante=%s; NUNCA enviar si LIQUIDADO o DESISTIMIENTO)",
                        cid,
                        item.get("prestamo_id"),
                        item_id_log,
                        tipo,
                        motivo_estado,
                    )
                    omitidos_desistimiento += 1
                    _report_progress(idx + 1)
                    continue
                if item_excluido_por_dia_siguiente_en_envio(
                    tipo, item, claves_dia[0], claves_dia[1]
                ):
                    logger.info(
                        "[notif_dedup] Omitido por exclusion mutua (titular en dia siguiente) "
                        "cliente_id=%s prestamo_id=%s item=%s tipo=%s",
                        cid,
                        item.get("prestamo_id"),
                        item_id_log,
                        tipo,
                    )
                    omitidos_desistimiento += 1
                    _report_progress(idx + 1)
                    continue
                if item_excluido_por_prejudicial_en_envio(
                    tipo, item, claves_prej[0], claves_prej[1]
                ):
                    logger.info(
                        "[notif_dedup] Omitido por exclusion mutua (titular en 2 Cuotas) "
                        "cliente_id=%s prestamo_id=%s item=%s tipo=%s",
                        cid,
                        item.get("prestamo_id"),
                        item_id_log,
                        tipo,
                    )
                    omitidos_desistimiento += 1
                    _report_progress(idx + 1)
                    continue
                if item_excluido_por_cobranzas_excel_en_envio(
                    tipo, item, claves_cobex[0], claves_cobex[1]
                ):
                    logger.info(
                        "[notif_dedup] Omitido por exclusion mutua (titular en Cobranzas Excel) "
                        "cliente_id=%s prestamo_id=%s item=%s tipo=%s",
                        cid,
                        item.get("prestamo_id"),
                        item_id_log,
                        tipo,
                    )
                    omitidos_desistimiento += 1
                    _report_progress(idx + 1)
                    continue
                if item_excluido_por_cuotas_4_mas_en_envio(
                    tipo, item, claves_c4mas[0], claves_c4mas[1]
                ):
                    logger.info(
                        "[notif_dedup] Omitido por exclusion mutua (titular en 4 cuotas y mas) "
                        "cliente_id=%s prestamo_id=%s item=%s tipo=%s",
                        cid,
                        item.get("prestamo_id"),
                        item_id_log,
                        tipo,
                    )
                    omitidos_desistimiento += 1
                    _report_progress(idx + 1)
                    continue
                sigue, motivo_pagado = item_sigue_elegible_mora_para_envio(
                    db, tipo, item, fecha_referencia=fecha_referencia
                )
                if not sigue:
                    logger.info(
                        "[notif_ya_pagado] Omitido (ya pago o salio de regla) "
                        "cliente_id=%s prestamo_id=%s cuota_id=%s item=%s tipo=%s motivo=%s",
                        cid,
                        item.get("prestamo_id"),
                        item.get("cuota_id"),
                        item_id_log,
                        tipo,
                        motivo_pagado,
                    )
                    omitidos_ya_pagado += 1
                    _report_progress(idx + 1)
                    continue
            tipo_tab_skip = _tipo_tab_para_persistencia(tipo)
            if (
                tipo_tab_skip
                and db is not None
                and forzar_destinos_prueba is None
                and not _tab_permite_reenvio_mismo_email(tipo_tab_skip)
            ):
                if _ya_enviado_en_sets(
                    tipo_tab_skip,
                    item.get("prestamo_id"),
                    (item.get("cedula") or "").strip(),
                    ya_pid,
                    ya_ced,
                ):
                    logger.info(
                        "[notif_ya_enviado] Omitido (ya enviado hoy/ventana lote; no reenviar) "
                        "tipo_tab=%s prestamo_id=%s cedula=%s desde=%s",
                        tipo_tab_skip,
                        item.get("prestamo_id"),
                        (item.get("cedula") or "").strip(),
                        _ventana_omitir.isoformat() if _ventana_omitir else "hoy_negocio",
                    )
                    omitidos_ya_enviado += 1
                    _report_progress(idx + 1)
                    continue
            tipo_cfg = config_envios.get(tipo) or {}
            # Masivos: nunca carta PDF de cobranza ni contexto de préstamo (comunicación general).
            if tipo == "MASIVOS":
                item.pop("contexto_cobranza", None)
                item.pop("_correlativo_envio", None)
                item.pop("prestamo_id", None)
            if tipo in TIPOS_NOTIFICACION_ELIMINADOS:
                omitidos_config += 1
                _report_progress(idx + 1)
                continue
            # Omitir solo cuando "Envío" está explícitamente desactivado (habilitado=False)
            if tipo_cfg.get("habilitado", True) is False:
                omitidos_config += 1
                _report_progress(idx + 1)
                continue
            plantilla_id = _parse_plantilla_id_desde_config(tipo_cfg.get("plantilla_id"))

            if paquete_estricto and db:
                if not _tipo_dos_dias_antes_solo_correo(tipo):
                    ok_plant, mot_plant = _validar_plantilla_email_estricta(db, plantilla_id)
                    if not ok_plant:
                        log_envio_paquete_incompleto(item_id_log, mot_plant, tipo)
                        omitidos_paquete_incompleto += 1
                        _report_progress(idx + 1)
                        continue
                requiere_pdf_cobranza = (
                    tipo != "MASIVOS"
                    and not _tipo_dos_dias_antes_solo_correo(tipo)
                    and not _tipo_solo_html_sin_pdf(tipo)
                    and not _tipo_menor_60_solo_pdf_fijo(tipo)
                )
                if requiere_pdf_cobranza and not _cfg_incluir_pdf_anexo(tipo_cfg):
                    log_envio_paquete_incompleto(
                        item_id_log, "incluir_pdf_anexo_desactivado_en_config", tipo
                    )
                    omitidos_paquete_incompleto += 1
                    _report_progress(idx + 1)
                    continue
                if (
                    (requiere_pdf_cobranza or _tipo_menor_60_solo_pdf_fijo(tipo))
                    and tipo_cfg.get("incluir_adjuntos_fijos", True) is False
                ):
                    log_envio_paquete_incompleto(
                        item_id_log, "incluir_adjuntos_fijos_no_puede_desactivarse", tipo
                    )
                    omitidos_paquete_incompleto += 1
                    _report_progress(idx + 1)
                    continue
                if requiere_pdf_cobranza and not item.get("prestamo_id"):
                    log_envio_paquete_incompleto(
                        item_id_log, "sin_prestamo_id_para_pdf_carta", tipo
                    )
                    omitidos_paquete_incompleto += 1
                    _report_progress(idx + 1)
                    continue

            # No reutilizar contexto de otro prestamo (mismo dict en lista, cache de UI, etc.).
            if db and item.get("prestamo_id"):
                ctx_existente = item.get("contexto_cobranza")
                if ctx_existente is not None and not contexto_cobranza_aplica_a_prestamo(
                    ctx_existente, item.get("prestamo_id")
                ):
                    item.pop("contexto_cobranza", None)
                    item.pop("_correlativo_envio", None)

            # Construir contexto_cobranza cuando haga falta: email COBRANZA, adjunto PDF (Carta_Cobranza) o plantilla con variables cobranza
            # Si "Incluir PDF" está marcado pero no hay plantilla (Texto por defecto), igual se construye contexto para adjuntar Carta_Cobranza.pdf
            if (
                db
                and tipo != "MASIVOS"
                and item.get("prestamo_id")
                and not item.get("contexto_cobranza")
            ):
                plantilla = db.get(PlantillaNotificacion, plantilla_id) if plantilla_id else None
                solo_correo_2d = _tipo_dos_dias_antes_solo_correo(tipo)
                solo_html_prej = _tipo_solo_html_sin_pdf(tipo)
                solo_pdf_fijo_m60 = _tipo_menor_60_solo_pdf_fijo(tipo)
                if solo_pdf_fijo_m60:
                    # Sin carta: contexto solo si la plantilla email usa variables de cobranza.
                    need_ctx = bool(
                        plantilla
                        and (
                            getattr(plantilla, "tipo", None) == "COBRANZA"
                            or plantilla_usa_variables_cobranza(plantilla)
                        )
                    )
                else:
                    need_ctx = (
                        not solo_html_prej
                        and (
                            (paquete_estricto and not solo_correo_2d)
                            or (plantilla and getattr(plantilla, "tipo", None) == "COBRANZA")
                            or _cfg_incluir_pdf_anexo(tipo_cfg)
                            or (plantilla and plantilla_usa_variables_cobranza(plantilla))
                        )
                    )
                if need_ctx:
                    ctx, corr = build_contexto_cobranza_para_item(
                        db, item, correlativos_en_batch, fecha_referencia=fecha_referencia
                    )
                    if ctx is not None:
                        item["contexto_cobranza"] = ctx
                        item["_correlativo_envio"] = corr
                        log_envio_contexto_cobranza(item_id_log, True)
                    else:
                        log_envio_contexto_cobranza(item_id_log, False, motivo="build_contexto_cobranza devolvió None")
            # Siempre datos reales en plantillas; en modo pruebas solo cambia el destinatario (email_pruebas)
            asunto, cuerpo = get_plantilla_asunto_cuerpo(db, plantilla_id, item, asunto_base, cuerpo_base, modo_pruebas=False)
            # Adjuntos disponibles en todas las pestañas según config: PDF con variables (carta cobranza) y PDF(s) fijos
            attachments: Optional[List[Tuple[str, bytes]]] = None
            body_html = None
            if plantilla_id and db:
                plantilla = db.get(PlantillaNotificacion, plantilla_id)
                if plantilla and item.get("contexto_cobranza") and (
                    getattr(plantilla, "tipo", None) == "COBRANZA" or plantilla_usa_variables_cobranza(plantilla)
                ):
                    body_html = cuerpo  # cuerpo renderizado con variables cobranza es HTML
            # Si el cuerpo es HTML (plantilla editor), enviar como multipart/alternative html.
            # La lista antigua omitia <p>, <ul>, etc.; con adjuntos Gmail mostraba solo texto plano.
            if body_html is None and cuerpo and cuerpo_parece_html(cuerpo):
                body_html = cuerpo
            # Adjuntos: carta (pestaña 2) y/o PDF fijos (pestaña 3). Menor a 60: solo fijos.
            incluir_pdf_anexo, incluir_adjuntos_fijos = _flags_adjuntos_envio(
                tipo, tipo_cfg, paquete_estricto
            )
            if incluir_pdf_anexo or incluir_adjuntos_fijos:
                try:
                    attachments = []
                    if incluir_pdf_anexo:
                        ctx_pdf = item.get("contexto_cobranza")
                        if ctx_pdf:
                            pdf_bytes = generar_carta_cobranza_pdf(ctx_pdf, db=db)
                            attachments.append((NOMBRE_PDF_CARTA_VARIABLE, pdf_bytes))
                    if incluir_adjuntos_fijos and db:
                        adjunto_fijo = get_adjunto_fijo_cobranza_bytes(db)
                        if adjunto_fijo:
                            attachments.append(adjunto_fijo)
                        tipo_caso = _CONFIG_TIPO_TO_TAB.get(tipo)
                        if tipo_caso:
                            for nombre, contenido in get_adjuntos_fijos_por_caso(db, tipo_caso):
                                attachments.append((nombre, contenido))
                    if not attachments:
                        attachments = None
                    _nombres_adj = (
                        ",".join(str(a[0]) for a in attachments if a and len(a) > 0)[:400]
                        if attachments
                        else ""
                    )
                    log_envio_adjuntos(
                        item_id_log,
                        len(attachments) if attachments else 0,
                        nombres=_nombres_adj or None,
                    )
                except Exception as e:
                    log_envio_adjuntos(
                        item_id_log,
                        len(attachments) if attachments else 0,
                        error=str(e),
                    )
                    log_envio_fallo("adjuntos", str(e))
                    if not attachments:
                        attachments = None
            if paquete_estricto:
                if _tipo_sin_paquete_pdf_obligatorio(tipo):
                    ok_pkg, mot_pkg = True, ""
                elif _tipo_menor_60_solo_pdf_fijo(tipo):
                    ok_pkg, mot_pkg = _adjuntos_cumplen_paquete_completo(
                        attachments, exigir_carta=False, exigir_pdf_fijo=True
                    )
                else:
                    ok_pkg, mot_pkg = _adjuntos_cumplen_paquete_completo(
                        attachments, exigir_carta=True, exigir_pdf_fijo=False
                    )
                if not ok_pkg:
                    relax_prueba = bool(
                        getattr(settings, "NOTIFICACIONES_PAQUETE_RELAX_SOLO_PRUEBA_DESTINO", False)
                    )
                    if relax_prueba and forzar_destinos_prueba is not None:
                        log = logging.getLogger(__name__)
                        log.warning(
                            "[notif_envio_paquete] RELAX_SOLO_PRUEBA_DESTINO: se envia correo de prueba con paquete "
                            "incompleto (%s). No aplica a envios masivos reales.",
                            mot_pkg,
                        )
                    else:
                        log_envio_paquete_incompleto(item_id_log, mot_pkg, tipo)
                        omitidos_paquete_incompleto += 1
                        _report_progress(idx + 1)
                        continue

            # Mismo HTML y adjuntos que producción; destino: prueba o cliente.
            # PREJUDICIAL (2 Cuotas) usa el mismo To que el resto (cliente / modo prueba),
            # BCC solo itmaster@ (forzado en send_email).
            bcc_list = _merge_bcc_tipo(tipo_cfg) or ["itmaster@rapicreditca.com"]
            if forzar_destinos_prueba is not None:
                to_email = [e.strip() for e in forzar_destinos_prueba if e and isinstance(e, str) and "@" in e.strip()]
                # Nunca forzar itmaster como destino de prueba de notificaciones.
                to_email = [
                    ("notificaciones@rapicreditca.com" if e.lower() == "itmaster@rapicreditca.com" else e)
                    for e in to_email
                ]
                # dedupe
                _seen_to: set[str] = set()
                _dedup: list = []
                for e in to_email:
                    low = e.lower()
                    if low in _seen_to:
                        _report_progress(idx + 1)
                        continue
                    _seen_to.add(low)
                    _dedup.append(e)
                to_email = _dedup or ["notificaciones@rapicreditca.com"]
            elif usar_solo_pruebas:
                ep = (email_pruebas or "").strip()
                if ep and "@" in ep and ep.lower() != "itmaster@rapicreditca.com":
                    to_email = [ep]
                    bcc_list = bcc_list or None
                else:
                    # itmaster u email invalido: no redirigir; enviar al cliente real + CCO.
                    c1 = (item.get("correo_1") or item.get("correo") or "").strip()
                    if (not c1 or "@" not in c1) and isinstance(item.get("correos"), list):
                        prim = item.get("correos")
                        if prim and isinstance(prim[0], str) and prim[0].strip():
                            c1 = prim[0].strip()
                    to_email = lista_correo_principal_para_notificaciones(c1)
                    bcc_list = bcc_list or None
            elif bloqueo_pruebas_sin_email:
                to_email = []  # Modo prueba activo pero sin correo de pruebas: no enviar a nadie
                bcc_list = None
            else:
                # Solo correo principal (correo 1). Incluye PREJUDICIAL / dia siguiente / menor 60 / 3 dias antes.
                c1 = (item.get("correo_1") or item.get("correo") or "").strip()
                if (not c1 or "@" not in c1) and isinstance(item.get("correos"), list):
                    prim = item.get("correos")
                    if prim and isinstance(prim[0], str) and prim[0].strip():
                        c1 = prim[0].strip()
                to_email = lista_correo_principal_para_notificaciones(c1)
                bcc_list = bcc_list or None

            email_sent_ok = False
            if to_email:
                # Red de seguridad final: NUNCA enviar si LIQUIDADO/DESISTIMIENTO
                # (aunque el item haya pasado filtros de listado o modo prueba).
                if db:
                    bloqueado2, motivo2 = item_bloqueado_para_envio_notificacion(db, item)
                    if bloqueado2:
                        logger.info(
                            "[notif_excl_estado] BLOQUEO_FINAL pre-send item=%s tipo=%s motivo=%s "
                            "(NUNCA enviar LIQUIDADO/DESISTIMIENTO)",
                            item_id_log,
                            tipo,
                            motivo2,
                        )
                        omitidos_desistimiento += 1
                        _report_progress(idx + 1)
                        continue
                tipo_tab_envio = _tipo_tab_para_persistencia(tipo)
                if tipo == "PAGO_2_DIAS_ANTES_PENDIENTE":
                    tipo_tab_envio = "d_2_antes_vencimiento"
                smtp_meta: dict = {}
                ok, msg = send_email(
                    to_email,
                    asunto,
                    cuerpo,
                    body_html=body_html,
                    bcc_emails=bcc_list or None,
                    attachments=attachments,
                    servicio="notificaciones",
                    tipo_tab=tipo_tab_envio,
                    respetar_destinos_manuales=bool(forzar_destinos_prueba),
                    smtp_session_metadata=smtp_meta,
                    smtp_lote=smtp_lote,
                )
                log_envio_email(item_id_log, to_email[0], ok, None if ok else msg)
                email_sent_ok = ok
                if ok:
                    enviados += 1
                    tt_ok = _tipo_tab_para_persistencia(tipo)
                    if tt_ok:
                        _marcar_enviado_en_sets(
                            tt_ok,
                            item.get("prestamo_id"),
                            (item.get("cedula") or "").strip(),
                            ya_pid,
                            ya_ced,
                        )
                else:
                    fallidos += 1
                    if es_limite_diario_gmail(msg) or bool(
                        smtp_meta.get("limite_diario_gmail")
                    ):
                        pausado_limite_gmail = True
                        motivo_pausa = (msg or "limite_diario_gmail")[:500]
                        logger.warning(
                            "[notif_envio] pausando lote por limite diario Gmail item=%s "
                            "procesados=%s/%s (no seguir quemando fallidos; reanudar manana)",
                            item_id_log,
                            idx + 1,
                            total_items,
                        )
                # Pausa entre SMTP (lotes hasta ~5000). Keepalive gunicorn evita SIGABRT.
                if not pausado_limite_gmail:
                    pause_s = float(
                        getattr(settings, "NOTIF_SMTP_INTER_MESSAGE_SLEEP", 1.25) or 1.25
                    )
                    time_mod.sleep(max(0.25, pause_s))
                tipo_tab = _tipo_tab_para_persistencia(tipo)
                if tipo_tab and db is not None:
                    # Commit por ítem: lotes de ~1000+ con PDF en memoria reventaban el worker
                    # (OOM / deploy) y un solo rollback al final borraba todo el historial SMTP.
                    adj_snapshot: Optional[List[Tuple[str, bytes]]] = None
                    if attachments:
                        adj_snapshot = [
                            (str(n or f"adjunto_{i}.pdf"), bytes(b))
                            for i, (n, b) in enumerate(attachments)
                            if b
                        ]
                        if not adj_snapshot:
                            adj_snapshot = None
                    envio_row = EnvioNotificacion(
                        tipo_tab=tipo_tab,
                        asunto=(asunto or "")[:500] if asunto else None,
                        email=unir_destinatarios_log(to_email, max_len=255),
                        nombre=(item.get("nombre") or "")[:255],
                        cedula=(item.get("cedula") or "")[:50],
                        exito=ok,
                        error_mensaje=None if ok else (msg or "")[:5000],
                        prestamo_id=item.get("prestamo_id"),
                        correlativo=item.get("_correlativo_envio"),
                        mensaje_html=body_html,
                        mensaje_texto=cuerpo if cuerpo else None,
                        metadata_tecnica=smtp_meta if smtp_meta else None,
                    )
                    try:
                        db.add(envio_row)
                        persistir_snapshot_envio_notificacion(db, envio_row, adj_snapshot)
                        db.commit()
                        persistidos_ok += 1
                    except Exception as e:
                        db.rollback()
                        log_envio_persistencia(1, False, error=str(e))
                        log_envio_fallo("persistencia", str(e), exc=e)
                    finally:
                        adj_snapshot = None
            else:
                if not usar_solo_pruebas:
                    sin_email += 1
            ultimo_procesado = idx + 1
            _report_progress(ultimo_procesado)
            if pausado_limite_gmail or cancelado_usuario:
                break
    if persistidos_ok:
        log_envio_persistencia(persistidos_ok, True)
    log_envio_resumen(
        enviados=enviados,
        fallidos=fallidos,
        sin_email=sin_email,
        omitidos_config=omitidos_config,
        modo_pruebas=modo_pruebas,
        omitidos_paquete_incompleto=omitidos_paquete_incompleto,
        omitidos_desistimiento=omitidos_desistimiento,
    )
    if omitidos_ya_pagado > 0:
        logger.info(
            "[notif_envio] omitidos_ya_pagado=%s (pago durante lote o salieron de regla)",
            omitidos_ya_pagado,
        )
    if enviados == 0 and len(items) > 0:
        log = logging.getLogger(__name__)
        if omitidos_paquete_incompleto > 0 and paquete_estricto:
            log.warning(
                "[notif_envio_diagnostico] enviados=0: %s items omitidos por paquete incompleto "
                "(NOTIFICACIONES_PAQUETE_ESTRICTO=true). Se exige plantilla activa y Carta_Cobranza.pdf "
                "valida (%%PDF), salvo PAGO_2_DIAS_ANTES_PENDIENTE (solo correo). "
                "Emergencia: NOTIFICACIONES_PAQUETE_ESTRICTO=false en .env.",
                omitidos_paquete_incompleto,
            )
        if omitidos_config > 0 and omitidos_paquete_incompleto == 0 and habilitados == 0:
            log.warning(
                "[notif_envio_diagnostico] enviados=0: ningun tipo tiene envio habilitado en "
                "Configuracion > Notificaciones > Envios (habilitado=false en todos).",
            )
        if bloqueo_pruebas_sin_email:
            log.warning(
                "[notif_envio_diagnostico] enviados=0: modo pruebas activo pero falta email_pruebas valido en "
                "notificaciones_envios; no se envia a clientes.",
            )
        if fallidos > 0:
            log.warning(
                "[notif_envio_diagnostico] enviados=0 pero fallidos=%s: revisar logs [SMTP_ENVIO] (SMTP, contrasena, rechazo).",
                fallidos,
            )
        if sin_email > 0 and not modo_pruebas and omitidos_paquete_incompleto == 0:
            log.warning(
                "[notif_envio_diagnostico] %s items sin correo de cliente en datos; no hay destinatario.",
                sin_email,
            )
    return {
        "enviados": enviados,
        "sin_email": sin_email,
        "fallidos": fallidos,
        "omitidos_config": omitidos_config,
        "omitidos_desistimiento": omitidos_desistimiento,
        "omitidos_paquete_incompleto": omitidos_paquete_incompleto,
        "omitidos_ya_enviado": omitidos_ya_enviado,
        "omitidos_ya_pagado": omitidos_ya_pagado,
        "procesados": int(
            ultimo_procesado
            if (pausado_limite_gmail or cancelado_usuario)
            else total_items
        ),
        "pausado_limite_gmail": bool(pausado_limite_gmail),
        "cancelado_usuario": bool(cancelado_usuario),
        "motivo_pausa": motivo_pausa,
    }

