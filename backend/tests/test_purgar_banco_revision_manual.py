"""Banco REVISION_MANUAL: no es emisor real; se borra de la cola sin revisión."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services.cobros.eliminar_reportados_cola import (
    purgar_reportados_banco_revision_manual,
    purgar_reportados_banco_revision_manual_hasta_vaciar,
)
from app.services.institucion_bancaria_requerida import (
    es_marcador_banco_revision_manual,
)


def _pr(**kwargs):
    base = dict(
        id=1,
        estado="en_revision",
        institucion_financiera="REVISION_MANUAL",
        referencia_interna="RPC-20260813-00001",
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_es_marcador_banco_revision_manual():
    assert es_marcador_banco_revision_manual("REVISION_MANUAL")
    assert es_marcador_banco_revision_manual(" revision manual ")
    assert not es_marcador_banco_revision_manual("Mercantil")
    assert not es_marcador_banco_revision_manual("")
    assert not es_marcador_banco_revision_manual(None)


def test_purga_borra_cola_revision_manual_y_no_toca_otros():
    db = MagicMock()
    marker = _pr(id=10, estado="en_revision", institucion_financiera="REVISION_MANUAL")
    otro = _pr(id=11, estado="pendiente", institucion_financiera="Mercantil")
    db.execute.return_value.scalars.return_value.all.return_value = [marker, otro]
    with patch(
        "app.api.v1.endpoints.cobros.listado_kpis_cache._drop_pagos_from_listado_kpis_cache"
    ), patch(
        "app.api.v1.endpoints.cobros.listado_kpis_cache._invalidate_cobros_listado_kpis_cache"
    ):
        n = purgar_reportados_banco_revision_manual(db)
    assert n == 1
    db.delete.assert_called_once_with(marker)
    db.commit.assert_called_once()


def test_purga_sin_filas_no_commit():
    db = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = []
    n = purgar_reportados_banco_revision_manual(db)
    assert n == 0
    db.delete.assert_not_called()
    db.commit.assert_not_called()


def test_payload_cache_oculta_banco_revision_manual():
    from app.api.v1.endpoints.cobros.reportados_routes import (
        _listado_kpis_sin_banco_revision_manual,
    )

    payload = {
        "items": [
            {"id": 1, "institucion_financiera": "REVISION_MANUAL", "estado": "en_revision"},
            {"id": 2, "institucion_financiera": "Mercantil", "estado": "en_revision"},
        ],
        "total": 2,
        "kpis": {"en_revision": 2, "pendiente": 0, "total": 2},
    }
    out = _listado_kpis_sin_banco_revision_manual(payload)
    assert [x["id"] for x in out["items"]] == [2]
    assert out["total"] == 1
    assert out["kpis"]["en_revision"] == 1
    assert out["kpis"]["total"] == 1


def test_purga_hasta_vaciar_repite_lotes():
    db = MagicMock()
    with patch(
        "app.services.cobros.eliminar_reportados_cola.purgar_reportados_banco_revision_manual",
        side_effect=[400, 400, 12],
    ) as mocked:
        total = purgar_reportados_banco_revision_manual_hasta_vaciar(db, limit=400)
    assert total == 812
    assert mocked.call_count == 3
