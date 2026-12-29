# -*- coding: utf-8 -*-
"""Recibos: cobertura de pagos manuales y automáticos en los lotes programados."""
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401
import app.services.recibos_conciliacion_email_job as job
from app.core.database import Base
from app.models.pago import Pago
from app.models.prestamo import Prestamo
from app.models.recibos_email_envio import RecibosEmailEnvio

TZ = ZoneInfo("America/Caracas")
HOY = date(2026, 12, 29)


def _t(h, m=0, dia=HOY):
    return datetime(dia.year, dia.month, dia.day, h, m)


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(
        engine, tables=[Prestamo.__table__, Pago.__table__, RecibosEmailEnvio.__table__]
    )
    s = sessionmaker(bind=engine)()

    @event.listens_for(RecibosEmailEnvio, "load")
    def _aware(target, _ctx):
        if target.creado_en is not None and target.creado_en.tzinfo is None:
            target.creado_en = target.creado_en.replace(tzinfo=TZ)

    original = job._filas_envio_recibos

    def _filas(db_, desde):
        return [
            (c, d, sl, cr.replace(tzinfo=TZ) if cr.tzinfo is None else cr)
            for c, d, sl, cr in original(db_, desde)
        ]

    monkeypatch.setattr(job, "_filas_envio_recibos", _filas)
    monkeypatch.setattr(job, "hoy_negocio", lambda: HOY)
    yield s
    event.remove(RecibosEmailEnvio, "load", _aware)
    s.close()


def _pago(db, ced="V11111111", reg=None, conc=None, estado="PAGADO", conciliado=True, usuario="gmail"):
    p = Pago(
        cedula_cliente=ced,
        fecha_pago=reg or _t(9),
        monto_pagado=50,
        estado=estado,
        conciliado=conciliado,
        fecha_registro=reg or _t(9),
        fecha_conciliacion=conc,
        usuario_registro=usuario,
        referencia_pago="R",
    )
    db.add(p)
    db.commit()
    return p


def _enviar(db, ced, corte):
    pagos = job.listar_pagos_recibos_ventana(db, fecha_dia=HOY, excluir_cedulas_ya_enviadas=True)
    job._registrar_envio_recibos(
        db, cedula_norm=ced, fecha_dia=HOY, pagos=pagos, corte=corte.replace(tzinfo=TZ)
    )
    db.commit()


def _pendientes(db):
    return job.listar_pagos_recibos_ventana(db, fecha_dia=HOY, excluir_cedulas_ya_enviadas=True)


def test_manual_y_automatico_entran(db):
    a = _pago(db, usuario="gmail-auto")
    b = _pago(db, ced="V22222222", usuario="operador@x.com")
    c = _pago(db, ced="V33333333", estado="", conciliado=True)
    _pago(db, ced="V44444444", estado="PENDIENTE", conciliado=False)
    _pago(db, ced="V55555555", estado="ANULADO_IMPORT", conciliado=True)
    assert {r["pago_id"] for r in _pendientes(db)} == {a.id, b.id, c.id}


def test_pago_aprobado_hoy_registrado_dias_antes(db):
    p = _pago(db, reg=_t(10, dia=HOY - timedelta(days=5)), conc=_t(12))
    assert [r["pago_id"] for r in _pendientes(db)] == [p.id]


def test_segundo_pago_mismo_dia_reenvia(db):
    _pago(db, reg=_t(9))
    _enviar(db, "V11111111", _t(10))
    assert _pendientes(db) == []
    p2 = _pago(db, reg=_t(11))
    rows = _pendientes(db)
    assert [r["pago_id"] for r in rows] == [p2.id] and rows[0]["reenvio"] is True
    _enviar(db, "V11111111", _t(11, 50))
    assert _pendientes(db) == []


def test_pendiente_de_anoche_se_arrastra(db):
    ayer = HOY - timedelta(days=1)
    enviado = _pago(db, ced="V22222222", reg=_t(20, dia=ayer))
    db.add(RecibosEmailEnvio(
        cedula_normalizada="V22222222", fecha_dia=ayer, slot=job.RECIBOS_VENTANA_SLOT,
        creado_en=_t(22, dia=ayer).replace(tzinfo=TZ),
    ))
    db.commit()
    tarde = _pago(db, reg=_t(23, dia=ayer))
    ids = [r["pago_id"] for r in job.listar_pagos_recibos_ventana(db, fecha_dia=HOY)]
    assert ids == [tarde.id] and enviado.id not in ids
    _enviar(db, "V11111111", _t(5))
    assert _pendientes(db) == []


def test_edicion_manual_encolada(db, monkeypatch):
    p = _pago(db, reg=_t(10, dia=HOY - timedelta(days=10)))
    assert _pendientes(db) == []
    monkeypatch.setattr(job, "_ahora_caracas", lambda: _t(14).replace(tzinfo=TZ))
    assert job.encolar_recibos_para_proximo_lote(db, [p.id]) == 1
    assert [r["pago_id"] for r in _pendientes(db)] == [p.id]
    _enviar(db, "V11111111", _t(15))
    assert _pendientes(db) == []
    monkeypatch.setattr(job, "_ahora_caracas", lambda: _t(16).replace(tzinfo=TZ))
    job.encolar_recibos_para_proximo_lote(db, [p.id])
    assert [r["pago_id"] for r in _pendientes(db)] == [p.id]


def test_conciliacion_utc_historica_no_reenvia(db):
    _pago(db, reg=_t(9), conc=_t(13))
    _enviar(db, "V11111111", _t(10))
    assert _pendientes(db) == []


def test_programar_edicion_encola_si_inmediato_off(monkeypatch):
    seen = []
    monkeypatch.setattr(job, "recibos_envio_inmediato_cartera_habilitado", lambda: False)
    monkeypatch.setattr(job, "encolar_recibos_para_proximo_lote", lambda _db, ids: seen.append(ids))
    with patch("app.core.database.SessionLocal"):
        job.programar_recibos_tras_cascada_aplicada(7)
        job.programar_intentar_envio_recibos_tras_pagos_en_cartera([8])
    assert seen == [[7]]
