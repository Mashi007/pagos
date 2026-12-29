# -*- coding: utf-8 -*-
"""Envío real de reportes Binance contra Postgres: aprobación automática."""

import io
import os
import random
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key-with-32-chars-123456")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL", "").startswith("postgresql"),
    reason="requiere Postgres",
)


def _serial() -> str:
    return "474" + "".join(random.choice("0123456789") for _ in range(15))


def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def entorno(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.endpoints.cobros_publico import routes
    from app.core.database import SessionLocal
    from app.models.cliente import Cliente
    from app.models.cuota import Cuota
    from app.models.prestamo import Prestamo

    async def _gemini(*_a, **_k):
        return {"coincide_exacto": False, "comentario": "Usuario operaciones"}

    monkeypatch.setattr(routes, "compare_form_with_image_async", _gemini)
    monkeypatch.setattr(
        routes, "_internal_staff_user", lambda *_a, **_k: SimpleNamespace(rol="admin")
    )
    monkeypatch.setattr(routes, "check_rate_limit_enviar_reporte", lambda *_a, **_k: None)
    monkeypatch.setattr(routes, "_cobros_public_otp_required", lambda *_a, **_k: False)
    monkeypatch.setattr(
        routes, "_procesar_recibo_y_correo_aprobado_background", lambda *_a, **_k: None
    )

    numero = str(random.randint(10_000_000, 29_999_999))
    from app.services.tasa_cambio_service import fecha_hoy_caracas

    hoy = fecha_hoy_caracas()
    db = SessionLocal()
    cliente = Cliente(
        cedula=f"V{numero}",
        nombres="Test Binance",
        telefono="0",
        email="binance@test.local",
        direccion="X",
        fecha_nacimiento=date(1990, 1, 1),
        ocupacion="T",
        estado="ACTIVO",
        usuario_registro="test@test.local",
        notas="binance",
    )
    db.add(cliente)
    db.flush()
    prestamo = Prestamo(
        cliente_id=cliente.id,
        cedula=cliente.cedula,
        nombres=cliente.nombres,
        total_financiamiento=Decimal("2000.00"),
        fecha_requerimiento=hoy,
        fecha_aprobacion=datetime.now() - timedelta(days=1),
        modalidad_pago="MENSUAL",
        numero_cuotas=1,
        cuota_periodo=Decimal("2000.00"),
        producto="T",
        analista="test@test.local",
        estado="APROBADO",
    )
    db.add(prestamo)
    db.flush()
    db.add(
        Cuota(
            prestamo_id=prestamo.id,
            numero_cuota=1,
            fecha_vencimiento=hoy + timedelta(days=30),
            monto=Decimal("2000.00"),
            saldo_capital_inicial=Decimal("2000.00"),
            saldo_capital_final=Decimal("0.00"),
            monto_capital=Decimal("2000.00"),
            monto_interes=Decimal("0.00"),
            total_pagado=None,
            estado="PENDIENTE",
        )
    )
    db.commit()
    db.close()

    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)

    def enviar(path, monto, serial, **extra):
        data = {
            "tipo_cedula": "V",
            "numero_cedula": numero,
            "fecha_pago": hoy.isoformat(),
            "institucion_financiera": "Binance",
            "numero_operacion": serial,
            "monto": str(monto),
            "moneda": "USD",
            "confirmacion_humana": "true",
            **extra,
        }
        r = client.post(path, data=data, files={"comprobante": ("c.png", _png(), "image/png")})
        assert r.status_code == 200, r.text
        return r.json()

    return enviar


def _reportado(ref):
    from sqlalchemy import select

    from app.core.database import SessionLocal
    from app.models.pago_reportado import PagoReportado

    db = SessionLocal()
    try:
        pr = db.execute(
            select(PagoReportado).where(PagoReportado.referencia_interna == ref)
        ).scalar_one()
        return SimpleNamespace(
            estado=pr.estado,
            observacion=pr.observacion or "",
            comentario=pr.gemini_comentario or "",
        )
    finally:
        db.close()


@pytest.mark.parametrize("path", ["/enviar-reporte", "/infopagos/enviar-reporte"])
def test_binance_hasta_400_se_aprueba(entorno, path):
    res = entorno(path, 400, _serial())
    assert res["ok"], res
    pr = _reportado(res["referencia_interna"])
    assert pr.estado == "importado", pr


@pytest.mark.parametrize("path", ["/enviar-reporte", "/infopagos/enviar-reporte"])
def test_binance_mayor_a_400_revision(entorno, path):
    res = entorno(path, 400.01, _serial())
    assert res["ok"], res
    pr = _reportado(res["referencia_interna"])
    assert pr.estado == "en_revision", pr
    assert "monto > 400" in pr.observacion


def test_binance_serial_duplicado_revision(entorno):
    from sqlalchemy import update

    from app.core.database import SessionLocal
    from app.models.pago_reportado import PagoReportado

    serial = _serial()
    primero = entorno("/infopagos/enviar-reporte", 450, serial)
    db = SessionLocal()
    db.execute(
        update(PagoReportado)
        .where(PagoReportado.referencia_interna == primero["referencia_interna"])
        .values(created_at=datetime.now() - timedelta(days=2))
    )
    db.commit()
    db.close()

    res = entorno("/infopagos/enviar-reporte", 100, serial, omitir_bloqueo_serial_cola="true")
    assert res["ok"], res
    pr = _reportado(res["referencia_interna"])
    assert pr.estado == "en_revision", pr
    assert "DUPLICADO" in pr.observacion


def test_binance_en_revision_previo_se_libera_si_no_es_duplicado_ni_alto(entorno):
    from sqlalchemy import select, update

    from app.core.database import SessionLocal
    from app.models.pago_reportado import PagoReportado
    from app.services.cobros.binance_aprobacion_automatica import (
        liberar_binance_en_revision,
    )

    res = entorno("/infopagos/enviar-reporte", 450, _serial())
    assert _reportado(res["referencia_interna"]).estado == "en_revision"
    db = SessionLocal()
    db.execute(
        update(PagoReportado)
        .where(PagoReportado.referencia_interna == res["referencia_interna"])
        .values(
            monto=140,
            estado="en_revision",
            falla_validadores_manual=True,
            gemini_coincide_exacto="false",
            observacion=None,
        )
    )
    db.commit()
    liberar_binance_en_revision(db, max_ids=20)
    pr = db.execute(
        select(PagoReportado).where(
            PagoReportado.referencia_interna == res["referencia_interna"]
        )
    ).scalar_one()
    estado = pr.estado
    db.close()
    assert estado == "importado"


def test_binance_serial_ya_en_cartera_es_duplicado(entorno):
    from app.core.database import SessionLocal
    from app.services.cobros.binance_aprobacion_automatica import binance_serial_duplicado

    serial = _serial()
    res = entorno("/infopagos/enviar-reporte", 120, serial)
    assert _reportado(res["referencia_interna"]).estado == "importado"
    db = SessionLocal()
    try:
        otro = SimpleNamespace(
            id=10**9, numero_operacion=serial, institucion_financiera="BINANCE"
        )
        assert binance_serial_duplicado(db, otro) is True
        otro.numero_operacion = _serial()
        assert binance_serial_duplicado(db, otro) is False
    finally:
        db.close()
