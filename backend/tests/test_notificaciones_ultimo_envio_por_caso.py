# -*- coding: utf-8 -*-
"""Cada notificacion guarda su propio ultimo envio: planificados, enviados, fecha y hora."""
from __future__ import annotations

import os
import sys
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.configuracion import Configuracion
from app.services.notificaciones_ultimo_envio_por_caso import (
    TZ_CARACAS,
    registrar_desde_resultado_envio,
    registrar_ultimo_envio_caso,
    ultimo_envio_guardado_de_tab,
)


def test_dos_notificaciones_no_comparten_el_mismo_kpi():
    engine = create_engine("sqlite://")
    Configuracion.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        cuando = datetime(2026, 12, 21, 2, 21, tzinfo=TZ_CARACAS)
        registrar_ultimo_envio_caso(
            db,
            tipo_caso="PAGO_1_DIA_ATRASADO",
            planificados=1088,
            enviados=970,
            cuando=cuando,
        )
        registrar_ultimo_envio_caso(
            db,
            tipo_caso="PREJUDICIAL",
            planificados=40,
            enviados=31,
            cuando=cuando,
        )
        db.commit()
        dia = ultimo_envio_guardado_de_tab(db, "dias_1_retraso")
        prej = ultimo_envio_guardado_de_tab(db, "prejudicial")
        assert dia is not None and prej is not None
        assert dia["planificados"] == 1088
        assert dia["enviados"] == 970
        assert dia["hora"] == "02:21"
        assert prej["planificados"] == 40
        assert prej["enviados"] == 31
        assert ultimo_envio_guardado_de_tab(db, "estado_cuenta") is None
    finally:
        db.close()
        engine.dispose()


def test_dia_siguiente_guarda_planificado_y_enviado_de_cada_notificacion():
    engine = create_engine("sqlite://")
    Configuracion.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        registrar_desde_resultado_envio(
            db,
            "PAGO_1_DIA_ATRASADO",
            {
                "total_en_lista": 1200,
                "enviados": 1100,
                "por_caso": {
                    "PAGO_1_DIA_ATRASADO": {"planificados": 1088, "enviados": 970},
                    "PREJUDICIAL": {"planificados": 40, "enviados": 31},
                    "PAGO_10_DIAS_ATRASADO": {"planificados": 0, "enviados": 0},
                },
            },
        )
        db.commit()
        dia = ultimo_envio_guardado_de_tab(db, "dias_1_retraso")
        prej = ultimo_envio_guardado_de_tab(db, "prejudicial")
        assert dia["planificados"] == 1088
        assert dia["enviados"] == 970
        assert prej["planificados"] == 40
        assert prej["enviados"] == 31
        assert ultimo_envio_guardado_de_tab(db, "dias_10_retraso") is None
    finally:
        db.close()
        engine.dispose()


def test_envio_vacio_no_borra_el_kpi_anterior():
    engine = create_engine("sqlite://")
    Configuracion.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        registrar_ultimo_envio_caso(
            db,
            tipo_caso="ESTADO_CUENTA",
            planificados=200,
            enviados=180,
            cuando=datetime(2026, 12, 21, 9, 0, tzinfo=TZ_CARACAS),
        )
        registrar_desde_resultado_envio(
            db,
            "ESTADO_CUENTA",
            {"total_en_lista": 0, "enviados": 0},
        )
        db.commit()
        kpi = ultimo_envio_guardado_de_tab(db, "estado_cuenta")
        assert kpi["planificados"] == 200
        assert kpi["enviados"] == 180
        assert kpi["hora"] == "09:00"
    finally:
        db.close()
        engine.dispose()


def test_pausa_gmail_cuenta_omitidos_ya_enviados_en_el_kpi():
    """Reanudacion con cupo: enviados=0 pero ya habia OK omitidos de la campana."""
    engine = create_engine("sqlite://")
    Configuracion.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        registrar_desde_resultado_envio(
            db,
            "PREJUDICIAL",
            {
                "total_en_lista": 3105,
                "enviados": 0,
                "omitidos_ya_enviado": 1711,
                "pausado_limite_gmail": True,
                "procesados": 1711,
            },
        )
        db.commit()
        kpi = ultimo_envio_guardado_de_tab(db, "prejudicial")
        assert kpi["planificados"] == 3105
        assert kpi["enviados"] == 1711
    finally:
        db.close()
        engine.dispose()


def test_reanudacion_sin_avance_no_pisa_kpi_con_cero():
    engine = create_engine("sqlite://")
    Configuracion.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        registrar_ultimo_envio_caso(
            db,
            tipo_caso="PREJUDICIAL",
            planificados=3105,
            enviados=1711,
            cuando=datetime(2026, 12, 21, 16, 0, tzinfo=TZ_CARACAS),
        )
        registrar_desde_resultado_envio(
            db,
            "PREJUDICIAL",
            {
                "total_en_lista": 3105,
                "enviados": 0,
                "omitidos_ya_enviado": 0,
                "pausado_limite_gmail": True,
            },
        )
        db.commit()
        kpi = ultimo_envio_guardado_de_tab(db, "prejudicial")
        assert kpi["planificados"] == 3105
        assert kpi["enviados"] == 1711
        assert kpi["hora"] == "16:00"
    finally:
        db.close()
        engine.dispose()
