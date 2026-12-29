"""Saneamiento de imágenes SVG subidas por usuarios."""
import re
import xml.etree.ElementTree as ET

_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_BLOCKED_TAGS = {"script", "foreignobject", "iframe", "embed", "object", "audio", "video", "handler", "listener", "set", "animate"}
_UNSAFE_VALUE = re.compile(r"(javascript:|vbscript:|data:text/html|@import|expression\()", re.I)
_SAFE_DATA_IMAGE = re.compile(r"^data:image/(png|jpe?g|gif|webp);", re.I)


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1].lower()


def sanitize_svg(content: bytes) -> bytes:
    """Devuelve el SVG sin scripts ni referencias externas. Lanza ValueError si no es válido."""
    lowered = content.lower()
    if b"<!entity" in lowered:
        raise ValueError("SVG con entidades no permitidas")
    content = re.sub(rb"<!DOCTYPE[^\[>]*(\[[^\]]*\])?\s*>", b"", content, flags=re.I)
    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        raise ValueError("SVG inválido") from e
    if _local(root.tag) != "svg":
        raise ValueError("SVG inválido")

    def clean(el: ET.Element) -> None:
        for attr, value in list(el.attrib.items()):
            name = _local(attr)
            compact = re.sub(r"\s+", "", value)
            if name.startswith("on") or _UNSAFE_VALUE.search(compact):
                del el.attrib[attr]
            elif name in ("href", "src") and not (value.startswith("#") or _SAFE_DATA_IMAGE.match(value)):
                del el.attrib[attr]
        if _local(el.tag) == "style" and el.text and _UNSAFE_VALUE.search(el.text):
            el.text = ""
        for child in list(el):
            if not isinstance(child.tag, str) or _local(child.tag) in _BLOCKED_TAGS:
                el.remove(child)
            else:
                clean(child)

    clean(root)
    ET.register_namespace("", _SVG_NS)
    ET.register_namespace("xlink", _XLINK_NS)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
