# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.api.v1.endpoints.cobros.reportados_listado_payload import (
    filtrar_items_duplicado_mismo_prestamo,
    observacion_es_duplicado_mismo_prestamo,
)
from app.api.v1.endpoints.cobros.reportados_routes import (
    _listado_kpis_sin_duplicado_mismo_prestamo,
)


def test_observacion_duplicado_mismo_prestamo():
    assert observacion_es_duplicado_mismo_prestamo(
        "DUPLICADO MISMO PRESTAMO: ya aplicado en este crédito"
    )
    assert observacion_es_duplicado_mismo_prestamo(
        "Gemini / duplicado mismo prestamo: serial"
    )
    assert not observacion_es_duplicado_mismo_prestamo(
        "DUPLICADO OTRO PRESTAMO: serial en otro crédito"
    )
    assert not observacion_es_duplicado_mismo_prestamo(None)


def test_filtrar_items_quita_solo_mismo_prestamo():
    items = [
        {
            "id": 1,
            "estado": "en_revision",
            "observacion": "DUPLICADO MISMO PRESTAMO: ya aplicado",
        },
        {
            "id": 2,
            "estado": "pendiente",
            "observacion": "DUPLICADO OTRO PRESTAMO: revisar",
        },
        {"id": 3, "estado": "pendiente", "observacion": None},
    ]
    kept, dropped = filtrar_items_duplicado_mismo_prestamo(items)
    assert [x["id"] for x in kept] == [2, 3]
    assert dropped == {"en_revision": 1}


def test_payload_cache_oculta_duplicado_mismo_prestamo():
    payload = {
        "items": [
            {
                "id": 1,
                "estado": "en_revision",
                "observacion": "DUPLICADO MISMO PRESTAMO: ya aplicado",
            },
            {
                "id": 2,
                "estado": "pendiente",
                "observacion": "Gemini no coincide exacto",
            },
        ],
        "total": 2,
        "kpis": {"en_revision": 1, "pendiente": 1, "total": 2},
    }
    out = _listado_kpis_sin_duplicado_mismo_prestamo(payload)
    assert [x["id"] for x in out["items"]] == [2]
    assert out["total"] == 1
    assert out["kpis"]["en_revision"] == 0
    assert out["kpis"]["pendiente"] == 1
    assert out["kpis"]["total"] == 1
