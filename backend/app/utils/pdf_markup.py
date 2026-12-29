# -*- coding: utf-8 -*-
"""Paragraph de ReportLab sin carga de recursos y escape de datos dinámicos."""
from __future__ import annotations

from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import utils as rl_utils
from reportlab.platypus.paragraph import Paragraph as _Paragraph, textTransformFrags
from reportlab.platypus.paraparser import ParaParser

_LINK_SCHEMES = ("https://", "http://", "mailto:", "tel:", "#")


def _sin_recursos_remotos(name, headers=None):
    raise IOError("ReportLab: carga de recursos remotos deshabilitada")


rl_utils.rlUrlRead = _sin_recursos_remotos


def pdf_text(value: Any) -> str:
    """Convierte un dato en texto literal para un Paragraph."""
    return escape("" if value is None else str(value))


class _SafeParaParser(ParaParser):
    def _ignorar(self, *args):
        pass

    start_img = end_img = _ignorar
    start_ondraw = start_onDraw = _ignorar
    start_index = _ignorar

    def _handle_link(self, tag, attributes):
        super()._handle_link(tag, attributes)
        frag = self._stack[-1]
        idx, href = frag.link[-1]
        if not href.lower().startswith(_LINK_SCHEMES):
            frag.link = frag.link[:-1] + [(idx, "#")]


class Paragraph(_Paragraph):
    """Paragraph que no carga imágenes ni ejecuta callbacks desde el marcado."""

    def _setup(self, text, style, bulletText, frags, cleaner):
        if frags is None:
            text = cleaner(text)
            parser = _SafeParaParser()
            parser.caseSensitive = self.caseSensitive
            try:
                parsed_style, frags, bullet_frags = parser.parse(text, style)
            except Exception:
                frags = None
            if frags is None:
                # Marcado inválido: se muestra como texto plano.
                text = pdf_text(text)
                parser = _SafeParaParser()
                parser.caseSensitive = self.caseSensitive
                parsed_style, frags, bullet_frags = parser.parse(text, style)
                if frags is None:
                    raise ValueError("No se pudo procesar el párrafo del PDF")
            style = parsed_style
            textTransformFrags(frags, style)
            if bullet_frags:
                bulletText = bullet_frags
        super()._setup(text, style, bulletText, frags, cleaner)
