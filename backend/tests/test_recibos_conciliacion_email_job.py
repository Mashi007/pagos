# -*- coding: utf-8 -*-
"""
Recibos: ventanas fecha_registro, sin casos, y ejecutar con send_email mockeado.

Desde backend/:
  pytest tests/test_recibos_conciliacion_email_job.py -v
"""
from __future__ import annotations

import os
import sys
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.database import SessionLocal
from app.services.cuota_estado import hoy_negocio
from app.services.recibos_conciliacion_email_job import (
    bounds_fecha_registro_recibos_dia_caracas_00_2345,
    ejecutar_recibos_envio_slot,
    intentar_envio_recibos_tras_pago_revision_manual,
    listar_pagos_recibos_ventana,
    usuario_puede_disparar_recibos_revision_manual,
)


@pytest.fixture(scope="function")
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def test_bounds_recibos_dia_caracas_00_2345():
    d = date(2026, 4, 19)
    s, e = bounds_fecha_registro_recibos_dia_caracas_00_2345(d)
    assert s == datetime(2026, 4, 19, 0, 0, 0)
    assert e == datetime(2026, 4, 19, 23, 59, 59)


def test_ejecutar_sin_casos_en_ventana():
    db = MagicMock()
    fixed = date(2026, 4, 19)
    with patch(
        "app.services.recibos_conciliacion_email_job.hoy_negocio",
        return_value=fixed,
    ), patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=[],
    ):
        out = ejecutar_recibos_envio_slot(db, fecha_dia=fixed, solo_simular=False)
    assert out["sin_casos_en_ventana"] is True
    assert out["pagos_en_ventana"] == 0
    assert out["enviados"] == 0


def test_ejecutar_simulacion_genera_pdf_sin_smtp_si_no_modo_pruebas():
    db = MagicMock()
    pagos = [
        {
            "pago_id": 900001,
            "cedula": "V-12345678",
            "cedula_normalizada": "V12345678",
            "fecha_registro": "2026-04-19T08:00:00",
            "monto_pagado": 1.0,
        }
    ]
    datos = {
        "cedula_display": "V-12345678",
        "nombre": "Cliente Prueba",
        "fecha_corte": date(2026, 4, 19),
        "prestamos_list": [{"id": 1, "producto": "X", "total_financiamiento": 100.0, "estado": "APROBADO"}],
        "amortizaciones_por_prestamo": [],
        "pagos_realizados": [],
        "emails": ["cliente@example.com"],
    }
    pdf_ok = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
    fixed = date(2026, 4, 19)
    with patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=pagos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.get_email_activo_servicio",
        return_value=True,
    ), patch(
        "app.services.recibos_conciliacion_email_job._ya_enviado_recibo",
        return_value=False,
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_datos_estado_cuenta_cliente",
        return_value=datos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.cliente_bloqueado_para_notificacion",
        return_value=(False, ""),
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_recibos_cliente_estado_cuenta",
        return_value=[],
    ), patch(
        "app.services.recibos_conciliacion_email_job.generar_pdf_estado_cuenta",
        return_value=pdf_ok,
    ) as m_pdf, patch(
        "app.services.recibos_conciliacion_email_job.get_modo_pruebas_email",
        return_value=(False, []),
    ), patch(
        "app.services.recibos_conciliacion_email_job.send_email",
    ) as m_send:
        out = ejecutar_recibos_envio_slot(db, fecha_dia=fixed, solo_simular=True)
    m_pdf.assert_called_once()
    m_send.assert_not_called()
    assert out["sin_casos_en_ventana"] is False
    assert out["cedulas_distintas"] == 1
    det = [x for x in out["detalles"] if x.get("motivo") == "simulacion_ok"]
    assert len(det) == 1
    assert det[0].get("emails") == ["cliente@example.com"]


def test_ejecutar_envio_mockea_smtp_y_pdf_valido():
    db = MagicMock()
    pagos = [
        {
            "pago_id": 900002,
            "cedula": "V-87654321",
            "cedula_normalizada": "V87654321",
            "fecha_registro": "2026-04-19T10:00:00",
            "monto_pagado": 2.5,
        }
    ]
    datos = {
        "cedula_display": "V-87654321",
        "nombre": "Otro Cliente",
        "fecha_corte": datetime(2026, 4, 19, 12, 0, 0),
        "prestamos_list": [{"id": 2, "producto": "Y", "total_financiamiento": 200.0, "estado": "APROBADO"}],
        "amortizaciones_por_prestamo": [],
        "pagos_realizados": [],
        "emails": ["otro@example.com"],
    }
    pdf_ok = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"

    fixed = date(2026, 4, 19)
    with patch(
        "app.services.recibos_conciliacion_email_job.hoy_negocio",
        return_value=fixed,
    ), patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=pagos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.get_email_activo_servicio",
        return_value=True,
    ), patch(
        "app.services.recibos_conciliacion_email_job._ya_enviado_recibo",
        return_value=False,
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_datos_estado_cuenta_cliente",
        return_value=datos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.cliente_bloqueado_para_notificacion",
        return_value=(False, ""),
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_recibos_cliente_estado_cuenta",
        return_value=[],
    ), patch(
        "app.services.recibos_conciliacion_email_job.generar_pdf_estado_cuenta",
        return_value=pdf_ok,
    ), patch(
        "app.services.recibos_conciliacion_email_job.send_email",
        return_value=(True, None),
    ) as m_send:
        out = ejecutar_recibos_envio_slot(db, fecha_dia=fixed, solo_simular=False)

    assert out["enviados"] == 1
    assert out["fallidos"] == 0
    assert out.get("omitidos_error_estado_cuenta", 0) == 0
    m_send.assert_called_once()
    kwargs = m_send.call_args.kwargs
    assert kwargs.get("servicio") == "recibos"
    assert kwargs.get("tipo_tab") == "recibos"
    args = m_send.call_args.args
    assert args[1]  # asunto
    atts = kwargs.get("attachments") or []
    assert len(atts) == 1
    assert atts[0][1].startswith(b"%PDF")
    assert db.add.call_count == 2
    db.commit.assert_called_once()


def test_filtro_alineado_omite_prestamo_bloqueado_no_el_aprobado():
    db = MagicMock()
    pr_ok = type("Pr", (), {"id": 10, "estado": "APROBADO", "cliente_id": 1})()
    pr_bad = type("Pr", (), {"id": 11, "estado": "DESISTIMIENTO", "cliente_id": 1})()
    scalars = MagicMock()
    scalars.all.return_value = [pr_ok, pr_bad]
    db.scalars.return_value = scalars
    with patch(
        "app.services.notificaciones_exclusion_desistimiento.cliente_ids_bloqueados_para_notificacion",
        return_value=set(),
    ):
        from app.services.recibos_conciliacion_email_job import (
            filtrar_pagos_recibos_alineados_listado,
        )

        out = filtrar_pagos_recibos_alineados_listado(
            db,
            [
                {
                    "pago_id": 1,
                    "prestamo_id": 10,
                    "cedula_normalizada": "V1",
                    "cedula": "V1",
                },
                {
                    "pago_id": 2,
                    "prestamo_id": 11,
                    "cedula_normalizada": "V1",
                    "cedula": "V1",
                },
            ],
        )
    assert [p["pago_id"] for p in out] == [1]


def test_varios_pagos_mismo_prestamo_un_solo_correo():
    """Tres PAGADO del mismo préstamo / cédula en la ventana → un SMTP y un RecibosEmailEnvio."""
    db = MagicMock()
    pagos = [
        {
            "pago_id": 11,
            "prestamo_id": 308,
            "cedula": "V-19379576",
            "cedula_normalizada": "V19379576",
            "fecha_registro": "2026-08-22T09:00:00",
            "monto_pagado": 50.0,
        },
        {
            "pago_id": 12,
            "prestamo_id": 308,
            "cedula": "V19379576",
            "cedula_normalizada": "V19379576",
            "fecha_registro": "2026-08-22T10:00:00",
            "monto_pagado": 40.0,
        },
        {
            "pago_id": 13,
            "prestamo_id": 308,
            "cedula": "V19379576",
            "cedula_normalizada": "V19379576",
            "fecha_registro": "2026-08-22T11:00:00",
            "monto_pagado": 52.0,
        },
    ]
    datos = {
        "cedula_display": "V19379576",
        "nombre": "Cliente Tres Pagos",
        "fecha_corte": date(2026, 8, 22),
        "prestamos_list": [{"id": 308, "producto": "X", "total_financiamiento": 400.0, "estado": "APROBADO"}],
        "amortizaciones_por_prestamo": [],
        "pagos_realizados": [],
        "emails": ["tres@example.com"],
    }
    pdf_ok = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
    fixed = date(2026, 8, 22)
    with patch(
        "app.services.recibos_conciliacion_email_job.hoy_negocio",
        return_value=fixed,
    ), patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=pagos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.get_email_activo_servicio",
        return_value=True,
    ), patch(
        "app.services.recibos_conciliacion_email_job._ya_enviado_recibo",
        return_value=False,
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_datos_estado_cuenta_cliente",
        return_value=datos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.cliente_bloqueado_para_notificacion",
        return_value=(False, ""),
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_recibos_cliente_estado_cuenta",
        return_value=[],
    ), patch(
        "app.services.recibos_conciliacion_email_job.generar_pdf_estado_cuenta",
        return_value=pdf_ok,
    ) as m_pdf, patch(
        "app.services.recibos_conciliacion_email_job.send_email",
        return_value=(True, None),
    ) as m_send:
        out = ejecutar_recibos_envio_slot(db, fecha_dia=fixed, solo_simular=False)

    assert out["pagos_en_ventana"] == 3
    assert out["cedulas_distintas"] == 1
    assert out["enviados"] == 1
    assert out["fallidos"] == 0
    m_send.assert_called_once()
    m_pdf.assert_called_once()
    enviados = [d for d in out["detalles"] if d.get("motivo") == "enviado"]
    assert len(enviados) == 1
    assert enviados[0]["pagos_en_ventana"] == 3
    assert enviados[0]["pagos_ids"] == [11, 12, 13]
    assert enviados[0]["prestamo_ids"] == [308]
    assert db.add.call_count == 2


def test_usuario_staff_revision_manual_dispara_recibos():
    assert usuario_puede_disparar_recibos_revision_manual(type("U", (), {"rol": "operador"})())
    assert usuario_puede_disparar_recibos_revision_manual({"rol": "administrador"})
    assert usuario_puede_disparar_recibos_revision_manual(type("U", (), {"rol": "gerente"})())
    assert not usuario_puede_disparar_recibos_revision_manual(type("U", (), {"rol": "viewer"})())
    assert not usuario_puede_disparar_recibos_revision_manual(None)


def test_intentar_envio_rm_ignora_si_no_origen_o_no_staff():
    db = MagicMock()
    pago = type("P", (), {"id": 1, "cedula_cliente": "V123", "estado": "PAGADO", "conciliado": True})()
    assert (
        intentar_envio_recibos_tras_pago_revision_manual(
            db, pago=pago, user=type("U", (), {"rol": "admin"})(), origen_revision_manual=False
        )
        is None
    )
    assert (
        intentar_envio_recibos_tras_pago_revision_manual(
            db, pago=pago, user=type("U", (), {"rol": "viewer"})(), origen_revision_manual=True
        )
        is None
    )


def test_reenvio_rm_un_correo_aunque_ya_enviado_hoy():
    """Pago subido en RM después del lote del día: un SMTP y un slot de reenvío."""
    db = MagicMock()
    pagos = [
        {
            "pago_id": 88,
            "prestamo_id": 12,
            "cedula": "V19379576",
            "cedula_normalizada": "V19379576",
            "fecha_registro": "2026-08-22T18:00:00",
            "monto_pagado": 96.0,
        }
    ]
    datos = {
        "cedula_display": "V19379576",
        "nombre": "Cliente RM",
        "fecha_corte": date(2026, 8, 22),
        "prestamos_list": [{"id": 12, "producto": "X", "total_financiamiento": 400.0, "estado": "APROBADO"}],
        "amortizaciones_por_prestamo": [],
        "pagos_realizados": [],
        "emails": ["rm@example.com"],
    }
    pdf_ok = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
    fixed = date(2026, 8, 22)
    with patch(
        "app.services.recibos_conciliacion_email_job.hoy_negocio",
        return_value=fixed,
    ), patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=pagos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.get_email_activo_servicio",
        return_value=True,
    ), patch(
        "app.services.recibos_conciliacion_email_job._ya_enviado_recibo",
        return_value=True,
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_datos_estado_cuenta_cliente",
        return_value=datos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.cliente_bloqueado_para_notificacion",
        return_value=(False, ""),
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_recibos_cliente_estado_cuenta",
        return_value=[],
    ), patch(
        "app.services.recibos_conciliacion_email_job.generar_pdf_estado_cuenta",
        return_value=pdf_ok,
    ), patch(
        "app.services.recibos_conciliacion_email_job.send_email",
        return_value=(True, None),
    ) as m_send:
        out = ejecutar_recibos_envio_slot(
            db,
            fecha_dia=fixed,
            solo_simular=False,
            solo_cedulas=["V19379576"],
            reenviar_si_ya_enviado=True,
        )
    m_send.assert_called_once()
    assert out["enviados"] == 1
    assert out["cedulas_distintas"] == 1
    added_types = [type(c.args[0]).__name__ for c in db.add.call_args_list]
    slots = [c.args[0].slot for c in db.add.call_args_list if type(c.args[0]).__name__ == "RecibosEmailEnvio"]
    assert len(slots) == 1 and slots[0].startswith("re_")
    assert any("EnvioNotificacion" in t for t in added_types)


def test_ejecutar_pasa_base_url_y_recibo_token_al_pdf_cuando_hay_base_publica():
    """El PDF adjunto debe poder incluir «Ver recibo» como en el portal (base + JWT)."""
    db = MagicMock()
    pagos = [
        {
            "pago_id": 900010,
            "cedula": "V-12345678",
            "cedula_normalizada": "V12345678",
            "fecha_registro": "2026-04-19T10:00:00",
            "monto_pagado": 1.0,
        }
    ]
    datos = {
        "cedula_display": "V-12345678",
        "nombre": "Cliente",
        "fecha_corte": date(2026, 4, 19),
        "prestamos_list": [{"id": 1, "producto": "X", "total_financiamiento": 100.0, "estado": "APROBADO"}],
        "amortizaciones_por_prestamo": [],
        "pagos_realizados": [],
        "emails": ["c@example.com"],
    }
    pdf_ok = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
    fixed = date(2026, 4, 19)
    with patch(
        "app.services.recibos_conciliacion_email_job.hoy_negocio",
        return_value=fixed,
    ), patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=pagos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.get_email_activo_servicio",
        return_value=True,
    ), patch(
        "app.services.recibos_conciliacion_email_job._ya_enviado_recibo",
        return_value=False,
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_datos_estado_cuenta_cliente",
        return_value=datos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.cliente_bloqueado_para_notificacion",
        return_value=(False, ""),
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_recibos_cliente_estado_cuenta",
        return_value=[],
    ), patch(
        "app.services.recibos_conciliacion_email_job.base_url_y_token_recibo_para_pdf_estado_cuenta",
        return_value=("https://api.example.com", "jwt-recibo-test"),
    ), patch(
        "app.services.recibos_conciliacion_email_job.generar_pdf_estado_cuenta",
        return_value=pdf_ok,
    ) as m_pdf, patch(
        "app.services.recibos_conciliacion_email_job.send_email",
        return_value=(True, None),
    ):
        ejecutar_recibos_envio_slot(db, fecha_dia=fixed, solo_simular=False)
    kw = m_pdf.call_args.kwargs
    assert kw.get("base_url") == "https://api.example.com"
    assert kw.get("recibo_token") == "jwt-recibo-test"


def test_ejecutar_email_recibos_desactivado_no_smtp():
    db = MagicMock()
    pagos = [
        {
            "pago_id": 900003,
            "cedula": "V-11111111",
            "cedula_normalizada": "V11111111",
            "fecha_registro": "2026-04-19T09:00:00",
            "monto_pagado": 1.0,
        }
    ]
    fixed = date(2026, 4, 19)
    with patch(
        "app.services.recibos_conciliacion_email_job.hoy_negocio",
        return_value=fixed,
    ), patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=pagos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.get_email_activo_servicio",
        return_value=False,
    ), patch(
        "app.services.recibos_conciliacion_email_job.send_email",
    ) as m_send:
        out = ejecutar_recibos_envio_slot(db, fecha_dia=fixed, solo_simular=False)
    m_send.assert_not_called()
    assert out.get("error") == "email_activo_recibos_desactivado"
    assert out["pagos_en_ventana"] == 1


def test_ejecutar_real_rechaza_fecha_distinta_a_hoy_sin_consultar_bd():
    """Envío real si fecha_dia ≠ hoy Caracas: no listar pagos ni enviar (regla job programado)."""
    db = MagicMock()
    ayer = hoy_negocio() - timedelta(days=1)
    with patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
    ) as m_listar:
        out = ejecutar_recibos_envio_slot(db, fecha_dia=ayer, solo_simular=False)
    m_listar.assert_not_called()
    assert out.get("error") == "envio_real_solo_fecha_recepcion_hoy_caracas"
    assert out.get("hoy_negocio") == hoy_negocio().isoformat()
    assert out["enviados"] == 0


def test_ejecutar_real_fecha_pasada_con_permite_lista_pagos():
    """Envío real día pasado con flag admin: sí consulta ventana (mismo criterio que listado)."""
    db = MagicMock()
    fixed = date(2026, 4, 19)
    ayer = date(2026, 4, 18)
    with patch(
        "app.services.recibos_conciliacion_email_job.hoy_negocio",
        return_value=fixed,
    ), patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=[],
    ) as m_listar:
        out = ejecutar_recibos_envio_slot(
            db,
            fecha_dia=ayer,
            solo_simular=False,
            permite_envio_real_fecha_no_hoy=True,
        )
    m_listar.assert_called_once()
    assert out.get("error") is None
    assert out["sin_casos_en_ventana"] is True
    assert out["pagos_en_ventana"] == 0


def test_listar_pagos_recibos_ventana_estructura_si_hay_datos(db):
    """Integración ligera: si la BD tiene filas que cumplen el criterio, validar claves."""
    rows = listar_pagos_recibos_ventana(db, fecha_dia=date(2020, 1, 1))
    assert isinstance(rows, list)
    if not rows:
        pytest.skip("Sin pagos conciliados PAGADO en ventana de prueba (BD vacía o sin coincidencias)")
    r0 = rows[0]
    assert set(r0.keys()) >= {
        "pago_id",
        "cedula",
        "cedula_normalizada",
        "fecha_registro",
        "monto_pagado",
    }
    assert isinstance(r0["pago_id"], int)


def test_edicion_recibos_solo_campos_negocio():
    from datetime import date as d

    from app.services.recibos_conciliacion_email_job import (
        edicion_requiere_reenvio_recibos,
        snapshot_campos_recibos_edicion,
    )

    pago = type(
        "P",
        (),
        {
            "monto_pagado": 10.0,
            "fecha_pago": d(2026, 9, 10),
            "prestamo_id": 1,
            "estado": "PAGADO",
            "cedula_cliente": "V12345678",
        },
    )()
    snap = snapshot_campos_recibos_edicion(pago)
    assert edicion_requiere_reenvio_recibos(snap, pago) is False
    pago.notas = "solo notas"
    assert edicion_requiere_reenvio_recibos(snap, pago) is False
    pago.monto_pagado = 11.0
    assert edicion_requiere_reenvio_recibos(snap, pago) is True
    pago.monto_pagado = 10.0
    pago.estado = "PENDIENTE"
    assert edicion_requiere_reenvio_recibos(snap, pago) is True
    pago.estado = "PAGADO"
    pago.prestamo_id = 2
    assert edicion_requiere_reenvio_recibos(snap, pago) is True
    pago.prestamo_id = 1
    pago.cedula_cliente = "V999"
    assert edicion_requiere_reenvio_recibos(snap, pago) is True


def test_programar_recibos_sin_ids_no_lanza_hilo():
    from app.services.recibos_conciliacion_email_job import (
        programar_intentar_envio_recibos_tras_pagos_en_cartera,
    )

    programar_intentar_envio_recibos_tras_pagos_en_cartera([])
    programar_intentar_envio_recibos_tras_pagos_en_cartera([0, None, "x"])


def test_intentar_recibos_cartera_reenvia_por_defecto(monkeypatch):
    import app.services.recibos_conciliacion_email_job as job

    seen: dict = {}

    def _fake_ejecutar(db, **kwargs):
        seen.update(kwargs)
        return {"enviados": 0}

    monkeypatch.setattr(job, "recibos_envio_inmediato_cartera_habilitado", lambda: True)
    monkeypatch.setattr(job, "get_email_activo_servicio", lambda _s: True)
    monkeypatch.setattr(job, "ejecutar_recibos_envio_slot", _fake_ejecutar)
    pago = type(
        "P",
        (),
        {
            "id": 1,
            "cedula_cliente": "V12345678",
            "estado": "PAGADO",
            "conciliado": True,
        },
    )()
    job.intentar_envio_recibos_tras_pago_en_cartera(MagicMock(), pago=pago)
    assert seen.get("reenviar_si_ya_enviado") is True


def test_programar_cartera_no_op_si_inmediato_desactivado(monkeypatch):
    import app.services.recibos_conciliacion_email_job as job

    monkeypatch.setattr(job, "recibos_envio_inmediato_cartera_habilitado", lambda: False)
    started: list = []

    def _fake_thread(*args, **kwargs):
        started.append(1)
        return MagicMock(start=lambda: None)

    monkeypatch.setattr(job.threading, "Thread", _fake_thread)
    job.programar_intentar_envio_recibos_tras_pagos_en_cartera([123])
    assert started == []


def test_programar_recibos_tras_cascada_reenvia_si_ya_enviado(monkeypatch):
    import app.services.recibos_conciliacion_email_job as job

    seen: list[tuple] = []

    def _fake(ids, **kwargs):
        seen.append((list(ids), kwargs.get("reenviar_si_ya_enviado")))

    monkeypatch.setattr(job, "programar_intentar_envio_recibos_tras_pagos_en_cartera", _fake)
    job.programar_recibos_tras_cascada_aplicada(None)
    job.programar_recibos_tras_cascada_aplicada(99)
    assert seen == [([99], True)]


def test_ejecutar_reporta_progreso_por_cedula():
    db = MagicMock()
    pagos = [
        {
            "pago_id": 1,
            "cedula": "V-111",
            "cedula_normalizada": "V111",
            "fecha_registro": "2026-04-19T08:00:00",
            "monto_pagado": 1.0,
        },
        {
            "pago_id": 2,
            "cedula": "V-222",
            "cedula_normalizada": "V222",
            "fecha_registro": "2026-04-19T09:00:00",
            "monto_pagado": 2.0,
        },
    ]

    def _datos(_db, cedula_norm, **_kwargs):
        return {
            "cedula_display": cedula_norm,
            "nombre": "Cliente",
            "fecha_corte": date(2026, 4, 19),
            "prestamos_list": [{"id": 1, "estado": "APROBADO"}],
            "amortizaciones_por_prestamo": [],
            "pagos_realizados": [],
            "emails": [f"{cedula_norm.lower()}@example.com"],
        }

    pdf_ok = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
    fixed = date(2026, 4, 19)
    vistos: list[dict] = []

    with patch(
        "app.services.recibos_conciliacion_email_job.listar_pagos_recibos_ventana",
        return_value=pagos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.get_email_activo_servicio",
        return_value=True,
    ), patch(
        "app.services.recibos_conciliacion_email_job._ya_enviado_recibo",
        return_value=False,
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_datos_estado_cuenta_cliente",
        side_effect=_datos,
    ), patch(
        "app.services.recibos_conciliacion_email_job.cliente_bloqueado_para_notificacion",
        return_value=(False, ""),
    ), patch(
        "app.services.recibos_conciliacion_email_job.obtener_recibos_cliente_estado_cuenta",
        return_value=[],
    ), patch(
        "app.services.recibos_conciliacion_email_job.generar_pdf_estado_cuenta",
        return_value=pdf_ok,
    ), patch(
        "app.services.recibos_conciliacion_email_job.get_modo_pruebas_email",
        return_value=(False, []),
    ), patch(
        "app.services.recibos_conciliacion_email_job.send_email",
    ):
        out = ejecutar_recibos_envio_slot(
            db,
            fecha_dia=fixed,
            solo_simular=True,
            on_progress=vistos.append,
        )

    assert out["cedulas_distintas"] == 2
    assert vistos[0]["procesados"] == 0
    assert vistos[0]["total"] == 2
    assert vistos[0]["en_curso"] == 0
    assert any(p["en_curso"] == 1 and p["procesados"] == 0 for p in vistos)
    assert any(p["procesados"] == 1 and p["en_curso"] == 0 for p in vistos)
    assert any(p["en_curso"] == 2 and p["procesados"] == 1 for p in vistos)
    assert vistos[-1]["procesados"] == 2
    assert vistos[-1]["total"] == 2
    assert vistos[-1]["en_curso"] == 0


def test_progreso_recibos_persiste_y_lee():
    from app.services.recibos_envio_progreso import (
        get_progreso_recibos,
        persist_progreso_recibos,
        snapshot_progreso_recibos,
    )

    store: dict = {}

    def _get(_model, clave):
        return store.get(clave)

    db = MagicMock()
    db.get.side_effect = _get

    def _add(obj):
        store[obj.clave] = obj

    db.add.side_effect = _add
    payload = snapshot_progreso_recibos(
        token="tok-1",
        estado="enviando",
        procesados=1,
        total=3,
        enviados=1,
        en_curso=2,
    )
    persist_progreso_recibos(db, payload)
    assert "recibos_envio_progreso" in store
    leido = get_progreso_recibos(db)
    assert leido is not None
    assert leido["token"] == "tok-1"
    assert leido["procesados"] == 1
    assert leido["en_curso"] == 2
    assert leido["total"] == 3

