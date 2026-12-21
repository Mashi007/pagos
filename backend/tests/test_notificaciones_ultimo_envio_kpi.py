# -*- coding: utf-8 -*-
"""KPI de evidencia: fecha, hora y cantidad del ultimo lote de cada notificacion."""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.envio_notificacion import EnvioNotificacion
from app.services.notificaciones_ultimo_envio_kpi import (
    HUECO_LOTE,
    partes_fecha_envio_negocio,
    ultimo_envio_desde_fechas,
    ultimo_envio_exitoso_kpi,
)


def test_ultimo_lote_agrupa_correos_cercanos_y_corta_en_el_hueco():
    fin = datetime(2026, 12, 21, 10, 45, 0)
    fechas = [
        fin,
        fin - timedelta(minutes=2),
        fin - timedelta(minutes=8),
        fin - timedelta(hours=5),
    ]
    out = ultimo_envio_desde_fechas(fechas)
    assert out is not None
    assert out["cantidad"] == 3
    assert out["fecha"] == "2026-12-21"
    assert out["hora"] == "10:45"


def test_hueco_igual_al_margen_sigue_en_el_mismo_lote():
    fin = datetime(2026, 12, 21, 11, 0, 0)
    out = ultimo_envio_desde_fechas([fin, fin - HUECO_LOTE])
    assert out is not None
    assert out["cantidad"] == 2


def test_sin_envios_no_inventa_fecha():
    assert ultimo_envio_desde_fechas([]) is None


def test_hora_naive_se_muestra_como_caracas():
    dia, hora = partes_fecha_envio_negocio(datetime(2026, 12, 21, 9, 5, 0))
    assert dia == "2026-12-21"
    assert hora == "09:05"


def test_kpi_desde_bd_cuenta_solo_el_ultimo_lote_exitoso_del_tipo():
    engine = create_engine("sqlite://")
    EnvioNotificacion.__table__.create(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        base = datetime(2026, 12, 21, 10, 0, 0)
        filas = [
            ("dias_1_retraso", True, base),
            ("dias_1_retraso", True, base + timedelta(minutes=3)),
            ("dias_1_retraso", False, base + timedelta(minutes=4)),
            ("dias_1_retraso", True, base - timedelta(hours=6)),
            ("prejudicial", True, base + timedelta(minutes=1)),
        ]
        for i, (tipo, ok, fecha) in enumerate(filas, start=1):
            db.add(
                EnvioNotificacion(
                    id=i,
                    fecha_envio=fecha,
                    tipo_tab=tipo,
                    email=f"c{i}@example.com",
                    exito=ok,
                )
            )
        db.commit()
        out = ultimo_envio_exitoso_kpi(db, "dias_1_retraso")
        assert out is not None
        assert out["cantidad"] == 2
        assert out["fecha"] == "2026-12-21"
        assert out["hora"] == "10:03"
        assert ultimo_envio_exitoso_kpi(db, "estado_cuenta") is None
    finally:
        db.close()
        engine.dispose()
