"""
Generador de Carta de Cobranza en PDF - Rapi-Credit, C.A.
Adjunto automático al email de cobranza. Usa datos del contexto (clientes, préstamos, cuotas).
La plantilla editable se almacena en configuracion con clave 'plantilla_pdf_cobranza' (JSON).
ReportLab no soporta <img> dentro de Paragraph; si la plantilla incluye un img con src data:image;base64,...,
se extrae y se usa como logo al inicio del PDF y se elimina la etiqueta del texto.
"""
import base64
import html
import io
import ipaddress
import json
import logging
import re
import socket
import tempfile
import urllib.parse
import urllib.request
from datetime import date
from typing import Any, Optional, Tuple

from app.utils.pdf_markup import pdf_text

logger = logging.getLogger(__name__)

# Colores corporativos (script original)
AZUL = "#1E3A6E"
NARANJA = "#E84C0E"
GRIS_TEXTO = "#444444"


def _sanitize_for_reportlab(text: Optional[str]) -> str:
    """
    Asegura que el texto sea renderizable por ReportLab con Helvetica (Latin-1).
    Reemplaza emoji y caracteres que no tiene la fuente por equivalentes ASCII.
    """
    if not text or not isinstance(text, str):
        return ""
    replacements = [
        ("\u2709", " "),   # envelope
        ("\u2706", " "),   # telephone
        ("\U0001f4cd", " "),  # round pushpin
        ("\U0001f4de", " "),  # telephone
        ("\U0001f4e7", " "),  # e-mail
        ("\u260e", " "),   # black phone
        ("\u2708", " "),   # airplane
    ]
    result = text
    for old, new in replacements:
        result = result.replace(old, new)
    result = "".join(
        c for c in result
        if ord(c) < 0x100 or c in "ÀÁÂÃÈÉÊÌÍÑÒÓÙÚàáâãèéêìíñòóùú¿¡"
    )
    return result


def _format_fecha(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    if isinstance(value, str):
        try:
            d = date.fromisoformat(value[:10])
            return d.strftime("%d/%m/%Y")
        except Exception:
            return str(value)
    return str(value)


def _format_fecha_larga_es(value: Any) -> str:
    """Formato largo en español: 23 de marzo de 2026."""
    meses = {
        1: "enero",
        2: "febrero",
        3: "marzo",
        4: "abril",
        5: "mayo",
        6: "junio",
        7: "julio",
        8: "agosto",
        9: "septiembre",
        10: "octubre",
        11: "noviembre",
        12: "diciembre",
    }
    d: Optional[date] = None
    if isinstance(value, date):
        d = value
    elif isinstance(value, str):
        try:
            d = date.fromisoformat(value[:10])
        except Exception:
            d = None
    if not d:
        return _format_fecha(value)
    return f"{d.day} de {meses.get(d.month, '')} de {d.year}"


def _datos_desde_contexto(contexto: dict, plantilla_override: Optional[dict] = None) -> dict:
    """Convierte contexto_cobranza a la estructura DATOS del PDF (ciudad, fecha_carta, etc.)."""
    plantilla_override = plantilla_override or {}
    cuotas = contexto.get("CUOTAS.VENCIMIENTOS") or contexto.get("cuotas_vencidas") or []
    fechas_cuotas = []
    monto_total = 0
    for c in cuotas:
        fv = c.get("fecha_vencimiento") if isinstance(c, dict) else getattr(c, "fecha_vencimiento", None)
        fechas_cuotas.append(_format_fecha(fv))
        m = c.get("monto") or c.get("monto_cuota") if isinstance(c, dict) else (getattr(c, "monto", None) or getattr(c, "monto_cuota", None))
        if m is not None:
            try:
                monto_total += float(m)
            except (TypeError, ValueError):
                pass
    fecha_carta = contexto.get("FECHA_CARTA")
    return {
        "ciudad": plantilla_override.get("ciudad_default") or "Guacara",
        "fecha_carta": _format_fecha(fecha_carta),
        "notificacion_num": str(contexto.get("PRESTAMOS.ID", "")),
        "tratamiento": contexto.get("CLIENTES.TRATAMIENTO") or "Sr(a).",
        "nombre_completo": contexto.get("CLIENTES.NOMBRE_COMPLETO") or "",
        "cedula": contexto.get("CLIENTES.CEDULA") or "",
        "monto_total_usd": f"{monto_total:.2f}",
        "num_cuotas": str(len(cuotas)),
        "fechas_cuotas": fechas_cuotas,
    }


def _get_plantilla_pdf_config(db=None) -> dict:
    """Carga plantilla editable desde configuracion (clave plantilla_pdf_cobranza)."""
    if db is None:
        return {}
    try:
        from app.models.configuracion import Configuracion
        row = db.get(Configuracion, "plantilla_pdf_cobranza")
        if row and row.valor:
            return json.loads(row.valor)
    except Exception as e:
        logger.warning("No se pudo cargar plantilla_pdf_cobranza: %s", e)
    return {}


def _dict_reemplazo_pdf(contexto: dict, datos: dict) -> dict:
    """
    Construye un diccionario plano para reemplazar variables en la plantilla PDF.
    Incluye claves de datos (monto_total_usd, num_cuotas, fechas_str, etc.) y de contexto
    (CLIENTES.NOMBRE_COMPLETO, FECHA_CARTA, PRESTAMOS.ID, NUMEROCORRELATIVO, TOTAL_ADEUDADO,
    CUOTAS_VENCIDAS, FECHAS_CUOTAS_PENDIENTES, etc.). Todas las variables se sustituyen con datos reales al enviar.
    """
    out = dict(datos)
    fechas_cuotas = datos.get("fechas_cuotas") or []
    out["fechas_str"] = ", ".join(fechas_cuotas)
    # Claves desde contexto (mismo que email cobranza)
    out["CLIENTES.TRATAMIENTO"] = datos.get("tratamiento", "") or contexto.get("CLIENTES.TRATAMIENTO") or "Sr(a)."
    out["CLIENTES.NOMBRE_COMPLETO"] = datos.get("nombre_completo", "") or contexto.get("CLIENTES.NOMBRE_COMPLETO") or ""
    out["CLIENTES.CEDULA"] = datos.get("cedula", "") or contexto.get("CLIENTES.CEDULA") or ""
    out["PRESTAMOS.ID"] = datos.get("notificacion_num", "") or str(contexto.get("PRESTAMOS.ID", ""))
    out["IDPRESTAMO"] = out["PRESTAMOS.ID"]
    out["FECHA_CARTA"] = datos.get("fecha_carta", "") or _format_fecha(contexto.get("FECHA_CARTA"))
    out["FECHA_CARTA_LARGA"] = _format_fecha_larga_es(contexto.get("FECHA_CARTA"))
    out["NUMEROCORRELATIVO"] = str(contexto.get("NUMEROCORRELATIVO", ""))
    out["TOTAL_ADEUDADO"] = str(contexto.get("TOTAL_ADEUDADO", ""))
    out["LOGO_URL"] = str(contexto.get("LOGO_URL", ""))
    out["CIUDAD"] = datos.get("ciudad", "") or out.get("ciudad", "")
    # Número de cuotas vencidas y fechas: si el contexto trae placeholder literal ({{...}}) usar valor calculado
    def _es_placeholder(s):
        return isinstance(s, str) and "{{" in s and "}}" in s
    val_cuotas = contexto.get("CUOTAS_VENCIDAS")
    val_fechas = contexto.get("FECHAS_CUOTAS_PENDIENTES")
    if val_cuotas is not None and not _es_placeholder(str(val_cuotas)):
        out["CUOTAS_VENCIDAS"] = str(val_cuotas)
    else:
        out["CUOTAS_VENCIDAS"] = out.get("num_cuotas", "") or str(len(fechas_cuotas))
    if val_fechas is not None and not _es_placeholder(str(val_fechas)):
        out["FECHAS_CUOTAS_PENDIENTES"] = str(val_fechas)
    else:
        out["FECHAS_CUOTAS_PENDIENTES"] = out["fechas_str"]
    # Placeholder estructural: fin de encabezado (se sustituye por vacío para que no quede literal en el PDF)
    out["ENCABEZADO_END"] = ""
    return out


def _reemplazar_variables_plantilla_pdf(texto: Optional[str], contexto: dict, datos: dict) -> str:
    """
    Reemplaza en texto todas las variables {{KEY}} y {KEY} con datos reales del contexto/BD.
    """
    if not texto:
        return ""
    reemplazo = _dict_reemplazo_pdf(contexto, datos)
    result = texto
    for key, value in reemplazo.items():
        if value is None:
            value = ""
        elif not isinstance(value, str):
            value = str(value)
        value = pdf_text(value)
        result = result.replace("{{" + key + "}}", value).replace("{" + key + "}", value)
    return result


def _normalizar_encabezado_editable(texto: str) -> str:
    """
    Mantiene "Estimado/a Cliente" si existe en la plantilla editable y elimina
    las líneas de encabezado redundantes (ciudad/fecha/notificación), ya que
    el flujo actual debe iniciar el contenido con el saludo.
    """
    if not texto:
        return ""
    t = texto
    # Normalizar línea ciudad/fecha (con variables) al formato largo.
    t = re.sub(
        r"(?:\{\{CIUDAD\}\}\s*,\s*)?\{\{FECHA_CARTA\}\}\s*<br\s*/?>",
        "{{CIUDAD}}, {{FECHA_CARTA_LARGA}}<br/>",
        t,
        flags=re.IGNORECASE,
    )
    # Convertir línea ya renderizada "Ciudad, 25/03/2026" -> solo fecha larga placeholder
    # (luego FECHA_CARTA_LARGA se sustituye con formato largo en español).
    t = re.sub(
        r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ\s]+,\s*\d{1,2}/\d{1,2}/\d{4}\s*<br\s*/?>",
        "{{CIUDAD}}, {{FECHA_CARTA_LARGA}}<br/>",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ\s]+,\s*\d{1,2}\s+de\s+[A-Za-záéíóúñ]+\s+de\s+\d{4}\s*<br\s*/?>",
        "{{CIUDAD}}, {{FECHA_CARTA_LARGA}}<br/>",
        t,
        flags=re.IGNORECASE,
    )
    # Quitar TODAS las líneas de notificación correlativa (placeholder o renderizada),
    # para reinsertar una sola en la posición correcta y evitar duplicados.
    t = re.sub(
        r"<b>\s*Notificaci[oó]n\s*N[°º]\s*\{\{NUMEROCORRELATIVO\}\}\s*</b>\s*<br\s*/?>?",
        "",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"Notificaci[oó]n\s*N[°º]\s*\{\{NUMEROCORRELATIVO\}\}\s*<br\s*/?>?",
        "",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"<b>\s*Notificaci[oó]n\s*N[°º]\s*[^<]+</b>(?:\s*(?:<br\s*/?>|\r?\n))?",
        "",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(
        r"Notificaci[oó]n\s*N[°º]\s*[0-9A-Za-z\-]+(?:\s|&nbsp;)*(?:<br\s*/?>|\r?\n)?",
        "",
        t,
        flags=re.IGNORECASE,
    )
    # Asegurar orden: fecha primero y luego saludo (con variables o ya renderizada).
    saludo_pat = r"(<b>\s*Estimado/a\s+Cliente\s*</b>\s*<br\s*/?>\s*<br\s*/?>?)"
    if re.search(saludo_pat, t, flags=re.IGNORECASE):
        # Caso placeholder.
        if "{{FECHA_CARTA_LARGA}}" in t or "{{FECHA_CARTA}}" in t:
            t = re.sub(
                r"\s*(?:\{\{CIUDAD\}\}\s*,\s*)?(?:\{\{FECHA_CARTA_LARGA\}\}|\{\{FECHA_CARTA\}\})\s*<br\s*/?>\s*",
                "",
                t,
                flags=re.IGNORECASE,
            )
            t = re.sub(
                saludo_pat,
                r"{{CIUDAD}}, {{FECHA_CARTA_LARGA}}<br/><b>Notificación N° {{NUMEROCORRELATIVO}}</b><br/><br/>\1",
                t,
                flags=re.IGNORECASE,
            )
        else:
            # Caso fecha ya renderizada (si llega como texto final).
            fecha_match = re.search(
                r"(\d{1,2}\s+de\s+[A-Za-záéíóúñ]+\s+de\s+\d{4}|\d{1,2}/\d{1,2}/\d{4})",
                t,
                flags=re.IGNORECASE,
            )
            if fecha_match:
                fecha_txt = fecha_match.group(1)
                t = re.sub(re.escape(fecha_txt), "", t, count=1)
                t = re.sub(
                    saludo_pat,
                    f"{fecha_txt}<br/><br/>" + r"\1",
                    t,
                    count=1,
                    flags=re.IGNORECASE,
                )
    return t


# Patrón para <img ... src="data:image/...;base64,..." ...> (captura el base64; orden flexible de atributos)
_IMG_BASE64_PATTERN = re.compile(
    r'<img\s+[^>]*?src\s*=\s*["\']data:image/(?:png|jpeg|gif);base64,([A-Za-z0-9+/=]+)["\'][^>]*>',
    re.IGNORECASE | re.DOTALL,
)
_IMG_REMOTE_PATTERN = re.compile(
    r'<img\s+[^>]*?src\s*=\s*["\'](https?://[^"\']+)["\'][^>]*>',
    re.IGNORECASE | re.DOTALL,
)


def _extraer_cuerpo_si_html_completo(texto: str) -> str:
    """
    Si el texto es un documento HTML completo (DOCTYPE/html/head/body),
    devuelve solo el contenido del body para que ReportLab no falle.
    ReportLab paraparser no acepta <!DOCTYPE>, <html>, <head>, <style>, etc.
    """
    if not texto or not texto.strip():
        return texto
    t = texto.strip()
    if re.search(r"<!DOCTYPE\s+html", t, re.IGNORECASE) or re.search(r"<html[\s>]", t, re.IGNORECASE):
        body_match = re.search(
            r"<body\s[^>]*>(.*)</body\s*>",
            t,
            re.IGNORECASE | re.DOTALL,
        )
        if body_match:
            t = body_match.group(1)
        else:
            body_match = re.search(r"<body>(.*)</body>", t, re.IGNORECASE | re.DOTALL)
            if body_match:
                t = body_match.group(1)
            else:
                t = re.sub(r"<head\s[^>]*>.*?</head\s*>", "", t, flags=re.IGNORECASE | re.DOTALL)
                t = re.sub(r"<head>.*?</head>", "", t, flags=re.IGNORECASE | re.DOTALL)
                t = re.sub(r"<!DOCTYPE[^>]*>", "", t, flags=re.IGNORECASE)
                t = re.sub(r"<html\s[^>]*>", "", t, flags=re.IGNORECASE)
                t = re.sub(r"</html\s*>", "", t, flags=re.IGNORECASE)
    return t


def _sanitize_anchor_tags_for_reportlab(html: str) -> str:
    """
    ReportLab paraparser solo acepta en <a>: href, name, target y atributos de fuente/color.
    No acepta 'class', 'data-cfemail', etc. (p. ej. Cloudflare email protection).
    Reemplaza cada <a ...> por <a href="..."> (y opcionalmente target="...") para evitar ValueError.
    """
    if not html or "<a " not in html.lower():
        return html

    def repl(match: re.Match) -> str:
        attrs_str = match.group(1)
        href_m = re.search(r'href\s*=\s*["\']([^"\']*)["\']', attrs_str, re.IGNORECASE)
        target_m = re.search(r'target\s*=\s*["\']([^"\']*)["\']', attrs_str, re.IGNORECASE)
        href = (href_m.group(1) if href_m else "").strip()
        target = target_m.group(1).strip() if target_m else None
        if href and target is not None:
            return f'<a href="{href}" target="{target}">'
        if href:
            return f'<a href="{href}">'
        return "<a>"

    return re.sub(r"<a\s+([^>]*)>", repl, html, flags=re.IGNORECASE)


def _html_para_reportlab(texto: str) -> str:
    """
    Convierte HTML con div/p/span/clases a un formato que ReportLab Paragraph acepta.
    ReportLab solo soporta <b>, <i>, <u>, <br/>, <font>, etc. No soporta <div>, <p>, class, style.
    Se convierten bloques a saltos de línea y se eliminan atributos no soportados.
    En <a> solo se dejan href y target (ReportLab no acepta class, data-cfemail, etc.).
    """
    if not texto or not texto.strip():
        return texto
    t = _extraer_cuerpo_si_html_completo(texto)
    # Normalizar <br> a <br/> (ReportLab: "No content allowed in br tag" si no es self-closing)
    t = re.sub(r"<br\s*/?\s*>", "<br/>", t, flags=re.IGNORECASE)
    # Quitar comentarios HTML
    t = re.sub(r"<!--.*?-->", "", t, flags=re.DOTALL)
    # Cerrar bloques como saltos de línea para mantener estructura.
    # Incluye etiquetas de tabla porque algunos usuarios pegan fragmentos <tr>/<td>.
    for tag in ("div", "p", "span", "h1", "h2", "h3", "li", "tr", "td", "th"):
        t = re.sub(rf"</{tag}\s*>", "<br/>", t, flags=re.IGNORECASE)
    # Quitar etiquetas de apertura con posibles atributos (class, style, etc.)
    for tag in ("div", "p", "span", "h1", "h2", "h3", "li", "ul", "ol", "table", "tbody", "thead", "tfoot", "tr", "td", "th"):
        t = re.sub(rf"<{tag}\s[^>]*>", "", t, flags=re.IGNORECASE)
        t = re.sub(rf"<{tag}\s*>", "", t, flags=re.IGNORECASE)
    # ReportLab Paragraph no soporta <img>; si llega imagen remota/base64 embebida en HTML, la retiramos.
    # El logo oficial del PDF se maneja por flujo separado.
    t = re.sub(r"<img\b[^>]*>", "", t, flags=re.IGNORECASE)
    # <strong> -> <b> para ReportLab
    t = t.replace("<strong>", "<b>").replace("</strong>", "</b>")
    # En <a> dejar solo href y target (ReportLab no acepta class, data-cfemail, etc.)
    t = _sanitize_anchor_tags_for_reportlab(t)
    # Eliminar líneas vacías de <br/> repetidos (opcional: dejar solo uno)
    t = re.sub(r"(<br/\s*>\s*){3,}", "<br/><br/>", t, flags=re.IGNORECASE)
    return t.strip()


def _extraer_logo_base64_de_plantilla(texto: str) -> Tuple[Optional[str], str]:
    """
    Si el texto contiene un <img src="data:image/...;base64,...">, extrae el base64,
    lo guarda en un archivo temporal PNG y devuelve (ruta_temporal, texto_sin_esa_etiqueta_img).
    ReportLab no renderiza img dentro de Paragraph; usar la ruta como logo al inicio del PDF.
    """
    if not texto:
        return None, texto
    match = _IMG_BASE64_PATTERN.search(texto)
    if not match:
        return None, texto
    b64 = match.group(1)
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception as e:
        logger.warning("Logo base64 en plantilla PDF no válido: %s", e)
        texto_sin_img = _IMG_BASE64_PATTERN.sub("", texto, count=1)
        return None, texto_sin_img
    try:
        f = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        f.write(raw)
        f.close()
        path = f.name
    except Exception as e:
        logger.warning("No se pudo escribir logo temporal para PDF: %s", e)
        texto_sin_img = _IMG_BASE64_PATTERN.sub("", texto, count=1)
        return None, texto_sin_img
    texto_sin_img = _IMG_BASE64_PATTERN.sub("", texto, count=1)
    return path, texto_sin_img


_LOGO_MAX_BYTES = 5 * 1024 * 1024


def _validar_url_publica(url: str) -> None:
    """Solo permite descargar logos desde servidores públicos http/https."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("URL de logo no permitida")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    for info in socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP):
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ValueError("URL de logo apunta a una red interna")


class _RedireccionPublica(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validar_url_publica(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _descargar_logo_remoto_a_temporal(url: str) -> Optional[str]:
    """
    Descarga un logo remoto (http/https) a un archivo temporal y devuelve su ruta.
    Retorna None si falla la descarga o el contenido no parece imagen.
    """
    try:
        _validar_url_publica(url)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "RapiCredit-PDF/1.0",
                "Accept": "image/*,*/*;q=0.8",
            },
        )
        opener = urllib.request.build_opener(_RedireccionPublica)
        with opener.open(req, timeout=8) as resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read(_LOGO_MAX_BYTES + 1)
        if not raw or len(raw) > _LOGO_MAX_BYTES:
            return None
        # Validación simple: content-type imagen o cabeceras binarias típicas.
        firma_ok = raw.startswith(b"\x89PNG") or raw.startswith(b"\xff\xd8\xff") or raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a")
        if ("image/" not in content_type) and not firma_ok:
            return None
        suffix = ".img"
        if "png" in content_type or raw.startswith(b"\x89PNG"):
            suffix = ".png"
        elif "jpeg" in content_type or "jpg" in content_type or raw.startswith(b"\xff\xd8\xff"):
            suffix = ".jpg"
        elif "gif" in content_type or raw.startswith(b"GIF8"):
            suffix = ".gif"
        f = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        f.write(raw)
        f.close()
        return f.name
    except Exception as e:
        logger.warning("No se pudo descargar logo remoto para PDF: %s", e)
        return None


def _extraer_logo_remoto_de_plantilla(texto: str) -> Tuple[Optional[str], str]:
    """
    Si el texto contiene <img src="https://...">, descarga el archivo y lo usa como logo.
    También elimina la etiqueta <img> del cuerpo para evitar que ReportLab falle en Paragraph.
    """
    if not texto:
        return None, texto
    match = _IMG_REMOTE_PATTERN.search(texto)
    if not match:
        return None, texto
    url = html.unescape((match.group(1) or "").strip())
    path = _descargar_logo_remoto_a_temporal(url) if url else None
    texto_sin_img = _IMG_REMOTE_PATTERN.sub("", texto, count=1)
    return path, texto_sin_img


def _infer_y0_solo_wordmark(img) -> Optional[int]:
    """
    Estima la fila Y donde empieza solo el wordmark (letras), sin el ícono superior.
    Usa densidad de tinta por fila en la mitad inferior de la imagen.
    Retorna None si no hay señal clara (usar recorte por porcentaje).
    """
    try:
        w, h = img.size
        if h < 40:
            return None
        px = img.load()
        row_fill: list[float] = []
        for y in range(h):
            n = 0
            for x in range(w):
                r, g, b, a = px[x, y]
                if a > 12 and (r + g + b) < 735:
                    n += 1
            row_fill.append(n / float(max(w, 1)))
        # Solo buscar texto en la mitad inferior (el ícono suele estar arriba).
        y_scan_min = int(h * 0.48)
        y_bottom = None
        for y in range(h - 1, y_scan_min - 1, -1):
            if row_fill[y] > 0.072:
                y_bottom = y
                break
        if y_bottom is None:
            return None
        y_top = y_bottom
        for y in range(y_bottom - 1, y_scan_min - 1, -1):
            if row_fill[y] > 0.038:
                y_top = y
            else:
                break
        # Hueco blanco encima de las letras → recortar desde la primera fila del wordmark.
        gap = 0
        for y in range(y_top - 1, max(0, int(h * 0.05)) - 1, -1):
            if row_fill[y] < 0.022:
                gap += 1
                if gap >= 6:
                    return y_top
            else:
                gap = 0
        # Sin hueco claro: usar y_top solo si la banda de texto empieza en la mitad inferior
        # (evita confundir la base del ícono con letras).
        if y_top >= int(h * 0.52):
            return y_top
        return None
    except Exception:
        return None


def _preparar_wordmark_logo(path: Optional[str]) -> Optional[str]:
    """
    Convierte el logo a formato wordmark para PDF:
    - recorta la parte superior (donde suele estar el isotipo/círculo),
    - deja la marca de texto,
    - elimina márgenes blancos sobrantes.
    Retorna ruta temporal de la imagen procesada o None si no se pudo procesar.
    """
    if not path:
        return None
    try:
        from PIL import Image as PILImage
    except Exception:
        return None
    try:
        img = PILImage.open(path).convert("RGBA")
        w, h = img.size
        if w < 20 or h < 20:
            return None

        # Solo letras: quitar ícono/círculo superior (detección de banda o recorte ~27% inferior).
        y0 = _infer_y0_solo_wordmark(img)
        if y0 is None:
            aspect_h_over_w = h / max(w, 1)
            if aspect_h_over_w <= 0.26:
                cropped = img.copy()
            else:
                y0 = int(h * 0.76)
                y0 = min(max(y0, int(h * 0.62)), int(h * 0.84))
                cropped = img.crop((0, y0, w, h))
        else:
            cropped = img.crop((0, y0, w, h))

        # Detectar contenido no blanco para quitar márgenes extra.
        px = cropped.load()
        cw, ch = cropped.size
        min_x, min_y = cw, ch
        max_x, max_y = 0, 0
        found = False
        for y in range(ch):
            for x in range(cw):
                r, g, b, a = px[x, y]
                # Pixel de "contenido": no blanco y visible.
                if a > 10 and not (r > 245 and g > 245 and b > 245):
                    found = True
                    if x < min_x:
                        min_x = x
                    if y < min_y:
                        min_y = y
                    if x > max_x:
                        max_x = x
                    if y > max_y:
                        max_y = y
        if found and max_x > min_x and max_y > min_y:
            # Más margen lateral para no cortar bordes de la "R".
            pad_x = max(6, int((max_x - min_x + 1) * 0.05))
            pad_y = max(2, int((max_y - min_y + 1) * 0.10))
            left = max(0, min_x - pad_x)
            top = max(0, min_y - pad_y)
            right = min(cw, max_x + pad_x + 1)
            bottom = min(ch, max_y + pad_y + 1)
            cropped = cropped.crop((left, top, right, bottom))

        # Recorte inteligente por columnas para quitar el punto aislado a la izquierda
        # sin tocar el trazo de la "R" ni alterar colores del wordmark.
        cw2, ch2 = cropped.size
        px2 = cropped.load()
        x_inicio_texto = 0
        for x in range(cw2):
            tinta_col = 0
            for y in range(ch2):
                r, g, b, a = px2[x, y]
                if a > 20 and not (r > 245 and g > 245 and b > 245):
                    tinta_col += 1
            # Letras tienen trazo alto en columna; un punto pequeño no supera este umbral.
            if tinta_col >= max(6, int(ch2 * 0.22)):
                x_inicio_texto = max(0, x - 2)
                break
        if x_inicio_texto > 0:
            cropped = cropped.crop((x_inicio_texto, 0, cw2, ch2))

        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        cropped.save(tmp.name, format="PNG")
        tmp.close()
        return tmp.name
    except Exception:
        return None


def build_pdf_bytes(
    datos: dict,
    logo_path: Optional[str] = None,
    encabezado_plantilla: Optional[str] = None,
    cuerpo_principal: Optional[str] = None,
    clausula_septima: Optional[str] = None,
    firma_plantilla: Optional[str] = None,
) -> bytes:
    """
    Genera el PDF de la carta de cobranza (ReportLab).
    datos: dict con ciudad, fecha_carta, notificacion_num, tratamiento, nombre_completo, cedula,
           monto_total_usd, num_cuotas, fechas_cuotas (list).
    logo_path: ruta al PNG del logo (opcional).
    encabezado_plantilla: bloque opcional antes del cuerpo (HTML compatible con Paragraph).
    cuerpo_principal / clausula_septima: textos opcionales (si no se pasan se usan los por defecto).
    firma_plantilla: si se indica, se usa en lugar del bloque fijo "Atentamente," + tabla (debe ser HTML compatible con Paragraph).
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT, TA_JUSTIFY
    from reportlab.platypus import SimpleDocTemplate, Spacer, Image, Table, TableStyle
    from app.utils.pdf_markup import Paragraph
    from reportlab.lib.utils import ImageReader
    import os

    azul = colors.HexColor(AZUL)
    naranja = colors.HexColor(NARANJA)
    gris = colors.HexColor(GRIS_TEXTO)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=2.5 * cm,
        rightMargin=2.5 * cm,
        topMargin=1.5 * cm,
        bottomMargin=2 * cm,
    )

    s_fecha = ParagraphStyle("fecha", fontSize=10, textColor=gris, alignment=TA_RIGHT, leading=14)
    s_notif = ParagraphStyle("notif", fontSize=10, textColor=gris, alignment=TA_RIGHT, bold=True, leading=14)
    s_dest = ParagraphStyle("dest", fontSize=11, textColor=azul, fontName="Helvetica-Bold", leading=16)
    s_cedula = ParagraphStyle("ced", fontSize=11, textColor=gris, leading=14)
    s_body = ParagraphStyle("body", fontSize=10.5, textColor=gris, leading=16, alignment=TA_JUSTIFY, spaceAfter=8)
    s_encabezado = ParagraphStyle(
        "encabezado",
        fontSize=10.5,
        textColor=gris,
        leading=16,
        alignment=TA_LEFT,
        leftIndent=10,
        spaceAfter=6,
    )
    s_clausula_titulo = ParagraphStyle("ctit", fontSize=10.5, textColor=azul, fontName="Helvetica-Bold", leading=16, alignment=TA_JUSTIFY, spaceAfter=4)
    s_clausula_texto = ParagraphStyle("ctex", fontSize=9.5, textColor=gris, leading=15, alignment=TA_JUSTIFY, leftIndent=40, rightIndent=20)
    s_firma = ParagraphStyle("firma", fontSize=10.5, textColor=azul, fontName="Helvetica-Bold", leading=14)
    s_slogan = ParagraphStyle("slogan", fontSize=10, textColor=naranja, fontName="Helvetica-BoldOblique", leading=14)
    s_footer_empresa = ParagraphStyle("fempresa", fontSize=11, textColor=colors.white, fontName="Helvetica-Bold")
    s_footer_rif = ParagraphStyle("frif", fontSize=9, textColor=colors.white, fontName="Helvetica-Bold")
    s_footer_dir = ParagraphStyle("fdir", fontSize=8, textColor=colors.white, leading=12)

    fechas_str = ", ".join(datos.get("fechas_cuotas") or [])

    story = []

    if logo_path and os.path.exists(logo_path):
        try:
            # Wordmark: ancho mayor, manteniendo proporción para evitar distorsión.
            logo_width = 8.0 * cm
            iw, ih = ImageReader(logo_path).getSize()
            ratio = (float(ih) / float(iw)) if iw else (1.0 / 4.5)
            logo_height = logo_width * ratio
            # Limitar altura para no robar espacio vertical en cartas largas.
            logo_height = min(logo_height, 1.6 * cm)
            logo = Image(logo_path, width=logo_width, height=logo_height)
            logo.hAlign = "LEFT"
            story.append(logo)
        except Exception as e:
            logger.warning("No se pudo cargar logo para PDF cobranza: %s", e)
    story.append(Spacer(1, 0.4 * cm))

    if encabezado_plantilla and encabezado_plantilla.strip():
        enc = _sanitize_for_reportlab(encabezado_plantilla.strip())
        # Si el encabezado trae "Ciudad, fecha", mostrar esa línea a la derecha
        # (aunque no venga como primera línea por limpieza de HTML/logo).
        parts = [p.strip() for p in re.split(r"<br\s*/?>", enc, flags=re.IGNORECASE) if p.strip()]
        if parts:
            idx_ciudad_fecha = -1
            for i, p in enumerate(parts):
                if re.search(
                    r".+,\s*(\d{1,2}/\d{1,2}/\d{4}|\d{1,2}\s+de\s+[A-Za-záéíóúñ]+\s+de\s+\d{4})$",
                    p,
                    flags=re.IGNORECASE,
                ):
                    idx_ciudad_fecha = i
                    break
            if idx_ciudad_fecha >= 0:
                linea_derecha = parts[idx_ciudad_fecha]
                story.append(Paragraph(linea_derecha, s_fecha))
                # Si la siguiente línea es correlativo, también va a la derecha debajo de la fecha.
                resto_parts = [p for j, p in enumerate(parts) if j != idx_ciudad_fecha]
                linea_correlativo = None
                if idx_ciudad_fecha + 1 < len(parts):
                    candidata = parts[idx_ciudad_fecha + 1]
                    if re.search(r"Notificaci[oó]n\s*N[°º]", candidata, flags=re.IGNORECASE):
                        linea_correlativo = candidata
                        resto_parts = [p for j, p in enumerate(parts) if j not in (idx_ciudad_fecha, idx_ciudad_fecha + 1)]
                if linea_correlativo:
                    story.append(Paragraph(linea_correlativo, s_notif))
                resto = "<br/>".join(resto_parts).strip()
                if resto:
                    story.append(Spacer(1, 0.12 * cm))
                    story.append(Paragraph(resto, s_encabezado))
                story.append(Spacer(1, 0.2 * cm))
            else:
                story.append(Paragraph(enc, s_encabezado))
                story.append(Spacer(1, 0.2 * cm))
        else:
            story.append(Paragraph(enc, s_encabezado))
            story.append(Spacer(1, 0.2 * cm))

    _default = (
        "Ante todo, queremos extenderle un cordial saludo, por medio del presente instrumento "
        "queremos recordarle que, a la presente fecha, usted mantiene un saldo pendiente correspondiente a "
        "<b><u>USD {monto_total_usd} ({num_cuotas}) CUOTAS PENDIENTES</u></b> "
        "por cancelación, de fechas: <b>({fechas_str})</b>"
    )
    if cuerpo_principal:
        monto_cuotas_html = cuerpo_principal
    else:
        fechas_str = ", ".join(datos.get("fechas_cuotas") or [])
        monto_cuotas_html = _default.format(
            monto_total_usd=datos.get("monto_total_usd", "0.00"),
            num_cuotas=datos.get("num_cuotas", "0"),
            fechas_str=pdf_text(fechas_str),
        )
    story.append(Paragraph(_sanitize_for_reportlab(monto_cuotas_html), s_body))

    p2 = (
        "Recuerde que el pago a tiempo le permite acceder a nuevos beneficios, es por ello, que le "
        "solicitamos realizar el pago de las cuotas pendientes en un lapso no mayor a 48 horas. "
        "<b>De igual manera podrá ver sus cuotas en el Cronograma de Pago y/o Contrato de Reserva de "
        "Dominio suscrito entre las partes.</b>"
    )
    story.append(Paragraph(p2, s_body))
    story.append(Spacer(1, 0.3 * cm))

    story.append(
        Paragraph(
            "Recordando lo que establece el Contrato de RESERVA DE DOMINIO Suscrito entre partes en su <b>Cláusula Séptima:</b>",
            s_clausula_titulo,
        )
    )
    clausula = clausula_septima or (
        "Es pacto expreso de esta negociación, que el incumplimiento del presente contrato por parte de "
        "<b>EL COMPRADOR (A),</b> y en especial la falta del pago al vencimiento de (2) dos o más cuotas "
        "conforme a los términos establecidos por la Ley, dará derecho a exigir el pago inmediato de la "
        "totalidad del saldo deudor, declarar resuelto de pleno derecho el presente Contrato y recuperar "
        "la propiedad y posesión del bien objeto de esta venta. En caso de devolución <b>EL COMPRADOR (A),</b> "
        "conviene con <b>EL VENDEDOR (A),</b> recoger el vehículo donde se encuentre, sin más avisos ni trámites. "
        "<b>EL COMPRADOR (A),</b> renuncia toda acción que pudiera corresponderle por la recuperación del bien "
        "vehículo, salvo la que la propia ley le acuerde."
    )
    story.append(Paragraph(_sanitize_for_reportlab(clausula), s_clausula_texto))
    story.append(Spacer(1, 0.6 * cm))

    story.append(Paragraph("Agradecemos su pronta atención a este asunto y esperamos su respuesta.", s_body))
    story.append(Spacer(1, 0.4 * cm))
    if firma_plantilla and firma_plantilla.strip():
        story.append(Paragraph(_sanitize_for_reportlab(firma_plantilla.strip()), s_body))
    else:
        story.append(Paragraph("Atentamente,", s_body))
        story.append(Spacer(1, 0.8 * cm))
        firma_data = [[
            Paragraph("<b>Departamento Cobranza</b>", s_firma),
            Paragraph("<b>RAPI-CREDIT, C.A.</b><br/>RIF. J-505363506", s_firma),
        ]]
        firma_table = Table(firma_data, colWidths=[8 * cm, 8 * cm])
        firma_table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ]))
        story.append(firma_table)

    slogan_table = Table([[Paragraph("¡Rapidez financiera!", s_slogan), ""]], colWidths=[8 * cm, 8 * cm])
    slogan_table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(slogan_table)
    story.append(Spacer(1, 0.8 * cm))

    footer_top = Table([[
        Paragraph("<b>RAPI-CREDIT, C.A</b>", s_footer_empresa),
        Paragraph("<b>J 50536350-6</b>", s_footer_rif),
    ]], colWidths=[9 * cm, 7 * cm])
    footer_top.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), azul),
        ("TEXTCOLOR", (0, 0), (-1, -1), colors.white),
        ("ALIGN", (0, 0), (0, 0), "LEFT"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (0, 0), 10),
        ("RIGHTPADDING", (1, 0), (1, 0), 10),
    ]))
    story.append(footer_top)

    footer_dir = Table([[
        Paragraph(
            _sanitize_for_reportlab("📍 C.C Profesional Guacara Plaza, Nivel PB, Local PB-12. Guacara, Carabobo.  "
            "✉ info@rapicreditca.com  🌐 rapicreditca.com  📷 rapicreditca  📞 0412 314 66 89"
            ),
            s_footer_dir,
        )
    ]], colWidths=[16 * cm])
    footer_dir.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#2B5BAA")),
        ("TEXTCOLOR", (0, 0), (-1, -1), colors.white),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(footer_dir)

    doc.build(story)
    return buf.getvalue()


def generar_carta_cobranza_pdf(contexto_cobranza: dict, db=None, logo_path: Optional[str] = None) -> bytes:
    """
    Genera el PDF de la carta de cobranza a partir del contexto (mismo que el email).
    contexto_cobranza: dict con CLIENTES.*, PRESTAMOS.ID, FECHA_CARTA, CUOTAS.VENCIMIENTOS, etc.
    Todas las variables {{KEY}} y {KEY} en la plantilla se sustituyen por datos reales de BD.
    Si la plantilla incluye <img src="data:image/...;base64,...">, se extrae y se usa como logo al inicio.
    db: sesión opcional para cargar plantilla editable (config plantilla_pdf_cobranza).
    logo_path: ruta al logo PNG (opcional; si no se pasa se usa logo de plantilla o settings).
    """
    plantilla = _get_plantilla_pdf_config(db)
    datos = _datos_desde_contexto(contexto_cobranza, plantilla)
    cuerpo = _reemplazar_variables_plantilla_pdf(
        plantilla.get("cuerpo_principal"), contexto_cobranza, datos
    )
    cuerpo = _normalizar_encabezado_editable(cuerpo)
    # _normalizar_encabezado_editable puede insertar {{FECHA_CARTA_LARGA}}; volver a sustituir.
    cuerpo = _reemplazar_variables_plantilla_pdf(cuerpo, contexto_cobranza, datos)
    encabezado_raw = _reemplazar_variables_plantilla_pdf(
        plantilla.get("encabezado")
        or plantilla.get("encabezado_html")
        or plantilla.get("header")
        or "",
        contexto_cobranza,
        datos,
    )
    encabezado_raw = _normalizar_encabezado_editable(encabezado_raw)
    encabezado_raw = _reemplazar_variables_plantilla_pdf(encabezado_raw, contexto_cobranza, datos)
    clausula = _reemplazar_variables_plantilla_pdf(
        plantilla.get("clausula_septima"), contexto_cobranza, datos
    )
    firma_raw = _reemplazar_variables_plantilla_pdf(
        plantilla.get("firma"), contexto_cobranza, datos
    )
    # Logo definitivo sin manipulación:
    # 1) Si LOGO_PDF_COBRANZA_PATH está configurado, usarlo como logo fijo.
    # 2) Si no, usar el <img> de plantilla (base64 o URL) o LOGO_URL del contexto.
    logo_path_plantilla = None
    logo_fijo_config = None
    try:
        from app.core.config import settings
        logo_fijo_config = getattr(settings, "LOGO_PDF_COBRANZA_PATH", None)
    except Exception:
        logo_fijo_config = None
    if logo_fijo_config and (str(logo_fijo_config).strip()):
        logo_path = str(logo_fijo_config).strip()
        # Quitar cualquier <img> del HTML para que ReportLab no lo procese como texto.
        encabezado_raw = re.sub(r"<img\b[^>]*>", "", encabezado_raw or "", flags=re.IGNORECASE)
        cuerpo = re.sub(r"<img\b[^>]*>", "", cuerpo or "", flags=re.IGNORECASE)
    else:
        # Si no hay logo fijo, tomar primer <img> disponible (encabezado/cuerpo).
        logo_path_plantilla, encabezado_raw = _extraer_logo_base64_de_plantilla(encabezado_raw or "")
        if not logo_path_plantilla:
            logo_path_plantilla, cuerpo = _extraer_logo_base64_de_plantilla(cuerpo or "")
        if not logo_path_plantilla:
            logo_path_plantilla, encabezado_raw = _extraer_logo_remoto_de_plantilla(encabezado_raw or "")
        if not logo_path_plantilla:
            logo_path_plantilla, cuerpo = _extraer_logo_remoto_de_plantilla(cuerpo or "")
    # Convertir HTML con div/p/class a formato que ReportLab Paragraph acepta (cuerpo, cláusula y firma)
    encabezado = _sanitize_for_reportlab(_html_para_reportlab(encabezado_raw or ""))
    cuerpo = _sanitize_for_reportlab(_html_para_reportlab(cuerpo or ""))
    clausula = _sanitize_for_reportlab(_html_para_reportlab(clausula or ""))
    firma_plantilla = _sanitize_for_reportlab(_html_para_reportlab(firma_raw or ""))
    if logo_path_plantilla:
        logo_path = logo_path_plantilla
    # Respaldo: usar LOGO_URL del contexto si no hubo <img> en plantilla.
    if not logo_path:
        logo_url_ctx = str(contexto_cobranza.get("LOGO_URL") or "").strip()
        if logo_url_ctx.lower().startswith(("http://", "https://")):
            logo_path = _descargar_logo_remoto_a_temporal(logo_url_ctx) or logo_path
            if logo_path and not logo_path_plantilla:
                logo_path_plantilla = logo_path
    if not logo_path:
        logo_path = logo_fijo_config
    try:
        return build_pdf_bytes(
            datos,
            logo_path=logo_path,
            encabezado_plantilla=encabezado or None,
            cuerpo_principal=cuerpo or None,
            clausula_septima=clausula or None,
            firma_plantilla=firma_plantilla or None,
        )
    finally:
        if logo_path_plantilla:
            try:
                import os
                os.unlink(logo_path_plantilla)
            except Exception:
                pass
