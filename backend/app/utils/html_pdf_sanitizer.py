# -*- coding: utf-8 -*-
"""Limpia HTML no confiable antes de convertirlo a PDF.

Conserva el formato visual del correo y elimina scripts, marcos, formularios
y cualquier recurso externo. Solo se permiten imágenes incrustadas (data:).
"""
from __future__ import annotations

import base64
import inspect
import io
import re
from functools import lru_cache
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

_ALLOWED_TAGS = frozenset(
    """a abbr address article aside b bdi bdo big blockquote br caption center cite code col
    colgroup dd del dfn div dl dt em figcaption figure font footer h1 h2 h3 h4 h5 h6 header hr
    i img ins kbd label li main mark nav ol p pre q s samp section small span strike strong
    style sub sup table tbody td tfoot th thead time tr tt u ul var wbr""".split()
)
_VOID_TAGS = frozenset("br col hr img wbr".split())
# Etiquetas cuyo contenido completo se descarta.
_DROP_CONTENT = frozenset(
    """script iframe frame frameset object embed applet noscript template svg math canvas
    audio video title textarea select option xmp noembed noframes plaintext""".split()
)
_ALLOWED_ATTRS = frozenset(
    """align alt bgcolor border cellpadding cellspacing class color colspan dir face height
    href id lang nowrap role rowspan size span src start style title type valign width
    background scope summary""".split()
)
_DATA_IMAGE = re.compile(
    r"^data:(image/(?:png|jpe?g|gif|webp|bmp)|application/octet-stream);base64,[A-Za-z0-9+/=\s]+$",
    re.IGNORECASE,
)
_LINK_SCHEMES = ("https://", "http://", "mailto:", "tel:", "#")
_CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
_CSS_IMPORT = re.compile(r"@import[^;]*;?", re.IGNORECASE)
_CSS_UNSAFE = re.compile(r"expression\s*\(|javascript\s*:|behavior\s*:|-moz-binding", re.IGNORECASE)

_LOGO_PATH = Path(__file__).resolve().parents[2] / "static" / "logo.png"
_LOGO_SUFFIX = "/logos/rapicredit-public.png"

PDF_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:"


@lru_cache(maxsize=1)
def _logo_data_uri() -> Optional[str]:
    try:
        raw = _LOGO_PATH.read_bytes()
    except OSError:
        return None
    mime = "image/jpeg" if raw.startswith(b"\xff\xd8") else "image/png"
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def _image_src(value: str) -> Optional[str]:
    value = (value or "").strip()
    if _DATA_IMAGE.match(value):
        return value
    parsed = urlparse(value) if value.lower().startswith(("http://", "https://")) else None
    if parsed is not None and parsed.path.lower().endswith(_LOGO_SUFFIX):
        # El logo propio se incrusta desde el disco, sin salir a la red.
        return _logo_data_uri()
    return None


def _clean_css(css: str) -> str:
    css = _CSS_IMPORT.sub("", css or "")
    css = _CSS_UNSAFE.sub("", css)

    def _url(m: re.Match) -> str:
        src = _image_src(m.group(2))
        return f"url('{src}')" if src else "none"

    return _CSS_URL.sub(_url, css)


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.drop_stack: list[str] = []
        self.in_style = False

    def handle_starttag(self, tag, attrs):
        if self.drop_stack:
            if tag in _DROP_CONTENT:
                self.drop_stack.append(tag)
            return
        if tag in _DROP_CONTENT:
            if tag not in ("embed", "frame"):
                self.drop_stack.append(tag)
            return
        if tag not in _ALLOWED_TAGS:
            return
        if tag == "img" and not any(n.lower() == "src" and _image_src(v or "") for n, v in attrs):
            return
        parts = [tag]
        for name, value in attrs:
            name = name.lower()
            if name not in _ALLOWED_ATTRS:
                continue
            value = value or ""
            if name in ("src", "background"):
                value = _image_src(value)
                if value is None:
                    continue
            elif name == "href":
                value = value.strip()
                if tag != "a" or not value.lower().startswith(_LINK_SCHEMES):
                    continue
            elif name == "style":
                value = _clean_css(value)
            parts.append(f'{name}="{escape(value, quote=True)}"')
        self.out.append("<" + " ".join(parts) + ">")
        if tag == "style":
            self.in_style = True

    def handle_startendtag(self, tag, attrs):
        if tag in _DROP_CONTENT:
            return
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.drop_stack:
            if tag == self.drop_stack[-1]:
                self.drop_stack.pop()
            return
        if tag not in _ALLOWED_TAGS or tag in _VOID_TAGS:
            return
        if tag == "style":
            self.in_style = False
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if self.drop_stack:
            return
        if self.in_style:
            self.out.append(_clean_css(data).replace("<", ""))
        else:
            self.out.append(escape(data, quote=False))


def sanitize_html_for_pdf(html: str) -> str:
    parser = _Sanitizer()
    parser.feed(html or "")
    parser.close()
    return "".join(parser.out)


def _solo_recursos_incrustados(uri, rel=None):
    uri = str(uri or "")
    if _DATA_IMAGE.match(uri):
        return uri
    # link_callback ignora valores vacíos, así que se devuelve una imagen vacía.
    return "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"


def create_pdf_xhtml2pdf(doc: str, dest: io.BytesIO):
    """xhtml2pdf sin acceso a red ni a archivos locales."""
    from xhtml2pdf import pisa

    kwargs = {"dest": dest, "encoding": "utf-8", "link_callback": _solo_recursos_incrustados}
    if "resource_policy" in inspect.signature(pisa.CreatePDF).parameters:
        from xhtml2pdf.config.resources import ResourceAccessPolicy

        kwargs["resource_policy"] = ResourceAccessPolicy(
            allow_remote=False, allow_private_networks=False, base_dir=None
        )
    return pisa.CreatePDF(doc, **kwargs)
