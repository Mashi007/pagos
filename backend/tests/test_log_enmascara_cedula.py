from starlette.requests import Request

from app.main import _path_para_log


def _req(query: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/x", "headers": [], "query_string": query.encode(), "server": ("t", 80), "scheme": "http"})


def test_cedula_queda_enmascarada():
    out = _path_para_log(_req("cedula=V12345678&page=2"))
    assert "V1234" not in out
    assert "5678" in out and "page=2" in out


def test_cedula_corta_no_se_muestra():
    assert "123" not in _path_para_log(_req("cedula_cliente=123"))
