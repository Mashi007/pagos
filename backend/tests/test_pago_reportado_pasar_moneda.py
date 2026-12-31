"""Al pasar un reporte en BS de cédula autorizada, el pago de cartera queda en BS."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.cobros.pago_reportado_pasar_moneda import (
    ErrorPasarReportadoMoneda,
    resolver_montos_al_pasar_reportado,
)


def _reporte_bs(**overrides):
    base = dict(
        moneda="BS",
        monto=800000.0,
        fecha_pago=date(2026, 10, 20),
        fuente_tasa_cambio="bcv",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _patches(monkeypatch, *, autorizada=True, fuente="bcv"):
    monkeypatch.setattr(
        "app.services.cobros.pago_reportado_pasar_moneda.cedula_autorizada_para_bs",
        lambda _db, _c: autorizada,
    )
    monkeypatch.setattr(
        "app.services.cobros.pago_reportado_pasar_moneda.fuente_tasa_bs_efectiva_para_cedula",
        lambda _db, _c, fuente_almacenada=None: fuente,
    )
    monkeypatch.setattr(
        "app.services.cobros.pago_reportado_pasar_moneda.obtener_tasa_por_fecha",
        lambda _db, _f: SimpleNamespace(
            tasa_oficial=900,
            tasa_bcv=800,
            tasa_binance=950,
        ),
    )


def test_pasar_bs_autorizado_deja_bolivares_y_no_toca_el_reporte(monkeypatch):
    _patches(monkeypatch, autorizada=True, fuente="bcv")
    pr = _reporte_bs()
    monto_antes = pr.monto
    moneda_antes = pr.moneda

    montos = resolver_montos_al_pasar_reportado(
        MagicMock(),
        pr,
        cedula_raw="V12345678",
        contexto="aprobar",
    )

    assert montos.moneda_registro == "BS"
    assert montos.monto_bs_original == pytest.approx(800000.0)
    assert montos.tasa_cambio_bs_usd == pytest.approx(800.0)
    assert montos.monto_pagado_usd == pytest.approx(1000.0)
    assert montos.fecha_tasa_referencia == date(2026, 10, 20)
    assert pr.monto == monto_antes
    assert pr.moneda == moneda_antes


def test_pasar_bs_sin_autorizacion_no_convierte_ni_pasa(monkeypatch):
    _patches(monkeypatch, autorizada=False, fuente="bcv")
    pr = _reporte_bs()
    with pytest.raises(ErrorPasarReportadoMoneda) as ei:
        resolver_montos_al_pasar_reportado(
            MagicMock(),
            pr,
            cedula_raw="V999",
            contexto="importar",
        )
    assert "autorizada" in ei.value.mensaje.lower()
    assert pr.moneda == "BS"
    assert pr.monto == pytest.approx(800000.0)


def test_pasar_usd_no_cambia_el_monto(monkeypatch):
    _patches(monkeypatch)
    pr = SimpleNamespace(
        moneda="USD",
        monto=150.5,
        fecha_pago=date(2026, 10, 20),
        fuente_tasa_cambio=None,
    )
    montos = resolver_montos_al_pasar_reportado(
        MagicMock(),
        pr,
        cedula_raw="V12345678",
    )
    assert montos.moneda_registro == "USD"
    assert montos.monto_pagado_usd == pytest.approx(150.5)
    assert montos.monto_bs_original is None
