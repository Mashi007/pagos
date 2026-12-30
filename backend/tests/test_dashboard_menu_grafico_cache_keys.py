"""Contrato: wrappers cacheados y warm usan las mismas claves/params por defecto."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "app" / "api" / "v1" / "endpoints" / "dashboard"


def test_resumen_cobranzas_uses_menu_grafico_cached():
    src = (DASHBOARD / "graficos.py").read_text(encoding="utf-8")
    assert 'menu_grafico_cached(\n        "resumen-cobranzas-mensual"' in src
    assert 'fecha_inicio or "2025-02-01"' in src


def test_financiamiento_inicial_uses_menu_grafico_cached():
    src = (DASHBOARD / "financiamiento_inicial.py").read_text(encoding="utf-8")
    assert 'menu_grafico_cached(\n        "financiamiento-inicial"' in src
    assert "def _compute_financiamiento_dashboard_inicial(" in src


def test_warm_includes_resumen_and_financiamiento():
    src = (DASHBOARD / "__init__.py").read_text(encoding="utf-8")
    assert '"resumen-cobranzas-mensual"' in src
    assert '"financiamiento-inicial"' in src
    assert "get_opciones_filtros(db=db)" in src
    assert "_compute_resumen_cobranzas_mensual" in src
    assert "_compute_financiamiento_dashboard_inicial" in src


def test_menu_refresh_endpoint_invalida_caches():
    """POST /menu/refresh debe existir y limpiar menú + opciones + universo."""
    src = (DASHBOARD / "__init__.py").read_text(encoding="utf-8")
    assert '"/menu/refresh"' in src
    assert "menu_grafico_cache_clear" in src
    assert "opciones_filtros_cache_clear" in src
    assert "invalidate_universo_analisis_cache" in src


def test_menu_grafico_cached_acepta_fresh():
    from app.api.v1.endpoints.dashboard.utils import (
        menu_grafico_cache_clear,
        menu_grafico_cache_set,
        menu_grafico_cache_key,
        menu_grafico_cached,
    )

    menu_grafico_cache_clear()
    key = menu_grafico_cache_key("unit-test-fresh", x=1)
    menu_grafico_cache_set(key, {"v": "stale"})

    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return {"v": "fresh"}

    # Sin fresh → hit de caché
    assert menu_grafico_cached("unit-test-fresh", compute, x=1) == {"v": "stale"}
    assert calls["n"] == 0
    # Con fresh → recalcula y reemplaza
    assert menu_grafico_cached("unit-test-fresh", compute, fresh=True, x=1) == {
        "v": "fresh"
    }
    assert calls["n"] == 1
    assert menu_grafico_cached("unit-test-fresh", compute, x=1) == {"v": "fresh"}
    assert calls["n"] == 1
