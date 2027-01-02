# -*- coding: utf-8 -*-
"""Binance: aprobación automática salvo serial duplicado o monto > 400."""

import os
import sys
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key-with-32-chars-123456")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.api.v1.endpoints.cobros import reportados_dedup_helpers as dedup
from app.api.v1.endpoints.cobros import reportados_validadores_helpers as validadores
from app.services.cobros import binance_aprobacion_automatica as baa
from app.services.cobros.cobros_publico_reporte_service import (
    aplicar_revision_manual_por_monto_alto_en_reportado,
)
from app.services.cobros.digitalizacion_revision_manual import (
    digitalizacion_requiere_revision_manual,
)
from app.services.cobros.saneamiento_aprobado_limbo import _puede_intentar_carga_automatica
from app.services.pagos_gmail.parse_campos_comprobante import (
    fusionar_validacion_reglas_monto_alto_escaneo,
    monto_requiere_revision_manual,
)
from app.services.pagos_gmail.plantilla_abcd_proceso_negocio import (
    PAGOS_GMAIL_CONDICION_UMBRAL,
    monto_gmail_sync_requiere_revision_manual_usd,
)

SERIAL = "474000759946477568"


def _pr(**kwargs):
    base = dict(
        id=10,
        referencia_interna="RPC-20261229-00001",
        nombres="A",
        apellidos="B",
        tipo_cedula="V",
        numero_cedula="12345678",
        institucion_financiera="BINANCE",
        monto=Decimal("150.00"),
        moneda="USD",
        fecha_pago=date(2026, 12, 29),
        numero_operacion=SERIAL,
        created_at=datetime(2026, 12, 29, 12, 0, 0),
        estado="pendiente",
        gemini_coincide_exacto="false",
        gemini_comentario="Usuario operaciones",
        observacion=None,
        correo_enviado_a=None,
        comprobante_imagen_id=None,
        canal_ingreso="infopagos",
        falla_validadores_manual=None,
        duplicado_en_pagos=False,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


@pytest.fixture
def sin_duplicados(monkeypatch):
    monkeypatch.setattr(baa, "_serial_exacto_en_pagos", lambda *a, **k: False)
    monkeypatch.setattr(baa, "documento_colisiona_evasion_registrado", lambda *a, **k: False)
    monkeypatch.setattr(baa, "primer_pago_id_mismo_serial_binance", lambda *a, **k: None)
    monkeypatch.setattr(baa, "primer_reportado_en_proceso_mismo_serial", lambda *a, **k: None)


@pytest.mark.parametrize("moneda", ["USD", "USDT", "BS"])
def test_umbral_superior_a_400(moneda):
    kw = dict(moneda=moneda)
    assert not monto_requiere_revision_manual(Decimal("399.99"), **kw)
    assert not monto_requiere_revision_manual(Decimal("400.00"), **kw)
    assert not monto_requiere_revision_manual(400, **kw)
    assert monto_requiere_revision_manual(Decimal("400.01"), **kw)
    assert monto_requiere_revision_manual(450.0, **kw)


@pytest.mark.parametrize("banco", ["BNC", "Mercantil", "BDV", "Zelle"])
@pytest.mark.parametrize("moneda", ["USD", "BS"])
def test_otros_bancos_usan_umbral_400(banco, moneda):
    ok = _pr(
        institucion_financiera=banco,
        moneda=moneda,
        monto=Decimal("400.00"),
        gemini_coincide_exacto="true",
    )
    assert validadores.motivos_falla_validadores_cola_manual(ok) == []
    assert _puede_intentar_carga_automatica(ok)
    alto = _pr(
        institucion_financiera=banco,
        moneda=moneda,
        monto=Decimal("400.01"),
        gemini_coincide_exacto="true",
    )
    assert validadores.motivos_falla_validadores_cola_manual(alto) == [
        "monto > 400: revisión manual"
    ]
    assert not _puede_intentar_carga_automatica(alto)
    assert _listar(alto).observacion == "monto > 400: revisión manual"


def test_binance_se_aprueba_aunque_gemini_no_coincida(sin_duplicados):
    for gem in ("false", "error", None, "true"):
        pr = _pr(gemini_coincide_exacto=gem, observacion="OCR incompleto")
        assert baa.motivos_revision_manual_binance(MagicMock(), pr) == []
        assert validadores.reportado_falla_validadores_cobros(MagicMock(), pr) is False


def test_binance_monto_alto_va_a_revision(sin_duplicados):
    pr = _pr(monto=Decimal("400.50"), moneda="USD")
    motivos = baa.motivos_revision_manual_binance(MagicMock(), pr)
    assert motivos == ["monto > 400: revisión manual"]
    baa.anotar_motivos_revision_manual_binance(pr, motivos)
    assert "monto > 400" in pr.observacion


def test_binance_en_bolivares_va_a_revision(sin_duplicados):
    pr = _pr(monto=Decimal("180.00"), moneda="BS")
    motivos = baa.motivos_revision_manual_binance(MagicMock(), pr)
    assert motivos == [baa.OBS_BINANCE_MONEDA_BS]
    assert validadores.reportado_falla_validadores_cobros(MagicMock(), pr) is True
    assert not _puede_intentar_carga_automatica(pr)
    baa.anotar_motivos_revision_manual_binance(pr, motivos)
    assert baa.OBS_BINANCE_MONEDA_BS in (pr.observacion or "")


@pytest.mark.parametrize(
    "fn,valor",
    [
        ("_serial_exacto_en_pagos", True),
        ("documento_colisiona_evasion_registrado", True),
        ("primer_pago_id_mismo_serial_binance", 77),
        ("primer_reportado_en_proceso_mismo_serial", (3, "RPC-X", "en_revision")),
    ],
)
def test_binance_serial_duplicado_va_a_revision(sin_duplicados, monkeypatch, fn, valor):
    monkeypatch.setattr(baa, fn, lambda *a, **k: valor)
    pr = _pr()
    assert baa.motivos_revision_manual_binance(MagicMock(), pr) == [
        baa.OBS_BINANCE_SERIAL_DUPLICADO
    ]
    assert validadores.reportado_falla_validadores_cobros(MagicMock(), pr) is True


def test_primer_reporte_no_es_duplicado_de_uno_posterior(sin_duplicados, monkeypatch):
    monkeypatch.setattr(
        baa,
        "primer_reportado_en_proceso_mismo_serial",
        lambda *a, **k: (20, "RPC-Y", "pendiente"),
    )
    assert baa.motivos_revision_manual_binance(MagicMock(), _pr()) == []


@pytest.mark.parametrize("serial", ["", "NA", "REV-MANUAL-123"])
def test_binance_sin_serial_va_a_revision(sin_duplicados, serial):
    pr = _pr(numero_operacion=serial)
    assert baa.motivos_revision_manual_binance(MagicMock(), pr) == [
        baa.OBS_BINANCE_SIN_SERIAL
    ]


def test_gate_de_contenido_binance():
    assert validadores.motivos_falla_validadores_cola_manual(
        _pr(observacion="NO CLIENTES")
    ) == []
    assert validadores.motivos_falla_validadores_cola_manual(
        _pr(duplicado_en_pagos=True)
    )
    assert validadores.motivos_falla_validadores_cola_manual(
        _pr(observacion="DUPLICADO COLA: otro reporte")
    )
    assert validadores.motivos_falla_validadores_cola_manual(_pr(monto=401.0))


def test_binance_pendiente_sigue_visible_en_cola(sin_duplicados):
    pr = _pr()
    assert validadores.actualizar_flag_falla_validadores(MagicMock(), pr) is True
    assert validadores._item_falla_validadores_cola_manual(pr) is True


def test_autoimport_y_saneamiento_respetan_umbral_binance():
    pr = _pr(monto=Decimal("450.00"))
    assert aplicar_revision_manual_por_monto_alto_en_reportado(
        monto=450.0, moneda_upper="USD", pr=pr
    )
    assert "superior a 400" in pr.gemini_comentario
    assert not _puede_intentar_carga_automatica(pr)
    assert _puede_intentar_carga_automatica(_pr(monto=Decimal("400.00")))


def test_escaneo_binance():
    msg = fusionar_validacion_reglas_monto_alto_escaneo(
        None, 401, moneda="USD"
    )
    assert msg and "superior a 400" in msg
    assert (
        digitalizacion_requiere_revision_manual(
            fecha_pago=None,
            institucion_financiera="BINANCE",
            numero_operacion=SERIAL,
            monto=100.0,
            notas_modelo="serial borroso, monto borroso",
        )
        is None
    )


def _listar(pr):
    valores = {
        "_cedulas_en_clientes_for_listado_rows": {"V12345678"},
        "_autorizados_bs_claves_cached": frozenset(),
        "_collect_candidatos_canon_desde_reportados": set(),
        "_pagos_canonicos_presentes_para_claves": set(),
        "_pagos_existentes_info_por_clave": {},
        "_pago_existente_info_resuelto": None,
        "_observacion_reglas_carga": [[]],
        "_row_tiene_recibo_pdf": False,
        "_merge_prestamo_objetivo_acum": ({}, set(), {}, {}),
        "primer_reportado_id_por_norm_batch": {},
        "documento_numero_desde_pago_reportado": ("", SERIAL),
    }
    patches = [patch.object(dedup, k, return_value=v) for k, v in valores.items()]
    for p in patches:
        p.start()
    try:
        return dedup._pago_reportado_list_items_from_rows(
            MagicMock(), [pr], include_financial_fields=False
        )[0]
    finally:
        for p in patches:
            p.stop()


def test_listado_binance_muestra_motivos_nuevos(sin_duplicados):
    assert _listar(_pr(monto=Decimal("500"))).observacion == "monto > 400: revisión manual"
    dup = _listar(_pr(estado="en_revision", observacion=baa.OBS_BINANCE_SERIAL_DUPLICADO))
    assert dup.observacion == baa.OBS_BINANCE_SERIAL_DUPLICADO
    auto = _listar(
        _pr(estado="en_revision", gemini_comentario="Usuario operaciones [AUTOIMPORT] sin préstamo")
    )
    assert auto.observacion == "[AUTOIMPORT] sin préstamo"
    assert _listar(_pr()).observacion is None
    assert (
        _listar(_pr(estado="en_revision", monto=Decimal("140.00"))).observacion is None
    )
    assert (
        _listar(_pr(estado="en_revision", moneda="BS", monto=Decimal("180.00"))).observacion
        == baa.OBS_BINANCE_MONEDA_BS
    )


def test_umbral_gmail():
    assert not monto_gmail_sync_requiere_revision_manual_usd("400.00")
    assert monto_gmail_sync_requiere_revision_manual_usd("400.01")
    assert monto_gmail_sync_requiere_revision_manual_usd("450")
    assert PAGOS_GMAIL_CONDICION_UMBRAL == "> 400"
