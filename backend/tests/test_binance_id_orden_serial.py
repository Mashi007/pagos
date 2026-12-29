"""Ids. de orden Binance Pay con prefijo 474 u otros no se tratan como serial Mercantil."""
import io
import json
from datetime import date
from types import SimpleNamespace

import pytest
from PIL import Image

from app.services.cobros.pago_reportado_documento import serial_comprobante_canonico_colision
from app.services.pago_binance_serial_unico import digitos_serial_binance
from app.services.pagos_gmail import gemini_service
from app.services.pagos_gmail.helpers import normalizar_referencia
from app.services.pagos_gmail.parse_campos_comprobante import (
    aplicar_reglas_ocr_post_gemini,
    clave_numero_operacion_canonico,
    corregir_numero_operacion_mercantil,
    extraer_serial_mercantil_7400,
    normalizar_campos_gemini_gmail,
    sanitizar_numero_operacion_comprobante,
)

IDS_BINANCE = [
    "474000759946477568",
    "474003435965071360",
    "474008712345678901",  # contiene 740087 + 9 dígitos
    "436166756159873024",
    "512740012345678901",
]
MERCANTIL = "740087452690993"
HOY = date(2026, 12, 29)


@pytest.mark.parametrize("id_orden", IDS_BINANCE)
def test_id_orden_binance_se_conserva_completo(id_orden):
    assert sanitizar_numero_operacion_comprobante(id_orden) == id_orden
    assert sanitizar_numero_operacion_comprobante(id_orden, institucion="BINANCE") == id_orden
    assert sanitizar_numero_operacion_comprobante(f"ID de orden: {id_orden}") == id_orden
    assert clave_numero_operacion_canonico(id_orden) == id_orden
    assert clave_numero_operacion_canonico(id_orden, institucion="BINANCE") == id_orden
    assert serial_comprobante_canonico_colision(id_orden) == id_orden
    assert digitos_serial_binance(id_orden) == id_orden
    assert normalizar_referencia(id_orden) == id_orden
    assert extraer_serial_mercantil_7400(id_orden) == ""
    assert corregir_numero_operacion_mercantil(id_orden, texto_auxiliar=id_orden) == id_orden


@pytest.mark.parametrize("id_orden", IDS_BINANCE)
@pytest.mark.parametrize("banco", ["BINANCE", ""])
def test_post_ocr_conserva_id_orden_binance(id_orden, banco):
    esc = aplicar_reglas_ocr_post_gemini(
        {"numero_operacion": id_orden, "institucion_financiera": banco, "notas": ""},
        perfil="escaner",
        ref_hoy=HOY,
    )
    assert esc["numero_operacion"] == id_orden
    gmail = normalizar_campos_gemini_gmail(
        {"fecha_pago": "NA", "numero_referencia": id_orden, "banco": banco or "NA"}
    )
    assert gmail["numero_referencia"] == id_orden


def test_gmail_formato_c_conserva_id_orden_474():
    fmt, fields = gemini_service._parse_formato_y_pagos_json(
        json.dumps(
            {
                "formato": "C",
                "fecha_pago": "NA",
                "cedula": "NA",
                "monto": "90",
                "numero_referencia": "474000759946477568",
                "banco": "NA",
                "control_usuario_operaciones": True,
            }
        )
    )
    assert fmt == "C"
    assert fields["numero_referencia"] == "474000759946477568"


def test_escaner_devuelve_id_orden_474(monkeypatch):
    payload = {
        "fecha_pago": "",
        "institucion_financiera": "BINANCE",
        "numero_operacion": "474003435965071360",
        "monto": 106,
        "moneda": "USD",
        "cedula_pagador_en_comprobante": "",
        "notas": "",
        "control_usuario_operaciones": True,
    }
    client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **_: SimpleNamespace(text=json.dumps(payload))
        )
    )
    monkeypatch.setattr(gemini_service, "_gemini_client", lambda _key: client)
    buf = io.BytesIO()
    Image.new("RGB", (400, 800), "white").save(buf, "JPEG")

    res = gemini_service.extract_infopagos_campos_desde_comprobante(
        "V12345678", buf.getvalue(), api_key="test"
    )
    assert res["ok"] is True
    assert res["numero_operacion"] == "474003435965071360"


def test_inferir_binance_desde_id_orden_con_740087():
    assert (
        gemini_service._inferir_institucion_desde_numero_operacion("474008712345678901")
        == "BINANCE"
    )


def test_serial_mercantil_sigue_extrayendose():
    dcme = "9213-20260331-151620-DCME-3122-A"
    assert sanitizar_numero_operacion_comprobante(MERCANTIL) == MERCANTIL
    assert sanitizar_numero_operacion_comprobante(f"{dcme} {MERCANTIL}") == MERCANTIL
    assert sanitizar_numero_operacion_comprobante(f"{MERCANTIL}{MERCANTIL}") == MERCANTIL
    assert sanitizar_numero_operacion_comprobante(f"{MERCANTIL}12") == MERCANTIL
    assert extraer_serial_mercantil_7400(f"{dcme}\nSerial: {MERCANTIL}") == MERCANTIL
    assert (
        corregir_numero_operacion_mercantil(
            dcme, institucion="Mercantil", texto_auxiliar=f"Serial: {MERCANTIL}"
        )
        == MERCANTIL
    )


def test_numero_largo_con_7400_sin_serial_mercantil_no_se_borra():
    largo = "12347400123456789012345"
    assert sanitizar_numero_operacion_comprobante(largo) == largo
