# -*- coding: utf-8 -*-
"""Acciones reservadas a itmaster y generación segura de PDFs."""
import io
import os
import sys
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.core.deps import invalidate_auth_user_cache
from app.core.it_master_access import IT_MASTER_EMAIL
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.cliente import Cliente
from app.models.prestamo import Prestamo
from app.models.user import User
from app.services.prestamos.permisos_it_master import (
    assert_cambios_prestamo_permitidos,
    transicion_estado_permitida,
)
from app.utils.html_pdf_sanitizer import create_pdf_xhtml2pdf, sanitize_html_for_pdf
from app.utils.pdf_markup import Paragraph, pdf_text

def _clave() -> str:
    return f"Clave-{uuid.uuid4().hex[:12]}!"


CLAVE = _clave()
OTRA = _clave()


def _headers(email):
    return {"Authorization": f"Bearer {create_access_token(email)}"}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def cuentas(client):
    db = SessionLocal()
    tag = uuid.uuid4().hex[:10]
    admin = User(email=f"adm-{tag}@test.local", cedula=f"A{tag}", password_hash="x",
                 nombre="Admin", rol="admin", is_active=True)
    db.add(admin)
    it = db.query(User).filter(User.email == IT_MASTER_EMAIL).first()
    creado = it is None
    if creado:
        it = User(email=IT_MASTER_EMAIL, cedula=f"I{tag}", password_hash="x",
                  nombre="IT", rol="admin", is_active=True)
        db.add(it)
    anterior = (it.password_hash, it.rol, it.is_active)
    it.password_hash, it.rol, it.is_active = get_password_hash(CLAVE), "admin", True
    db.commit()
    invalidate_auth_user_cache()
    r = client.post("/api/v1/auth/login", json={"email": IT_MASTER_EMAIL, "password": CLAVE})
    assert r.status_code == 200, r.text
    client.cookies.clear()
    yield {"admin": _headers(admin.email), "admin_id": admin.id,
           "it": {"Authorization": f"Bearer {r.json()['access_token']}"}, "it_id": it.id}
    db.delete(admin)
    if creado:
        db.delete(it)
    else:
        it.password_hash, it.rol, it.is_active = anterior
    try:
        db.commit()
    except Exception:
        db.rollback()
    db.close()


@pytest.fixture(scope="module")
def prestamo_id():
    db = SessionLocal()
    cedula = f"V{uuid.uuid4().int % 10**8:08d}"
    c = Cliente(cedula=cedula, nombres="Cliente Prueba", telefono="04140000004",
                email="cliente.it@example.com", direccion="Calle", fecha_nacimiento=date(1990, 1, 1),
                ocupacion="Test", estado="ACTIVO", usuario_registro="test@test.local", notas="")
    db.add(c)
    db.commit()
    p = Prestamo(cliente_id=c.id, cedula=cedula, nombres=c.nombres,
                 total_financiamiento=Decimal("500.00"), fecha_requerimiento=date.today(),
                 modalidad_pago="MENSUAL", numero_cuotas=5, cuota_periodo=Decimal("100.00"),
                 producto="TEST", estado="APROBADO", analista="test@test.local")
    db.add(p)
    db.commit()
    pid = p.id
    db.close()
    return pid


def test_otro_admin_no_modifica_itmaster(client, cuentas):
    url = f"/api/v1/usuarios/{cuentas['it_id']}"
    h = cuentas["admin"]
    assert client.put(url, json={"password": OTRA}, headers=h).status_code == 403
    assert client.put(url, json={"rol": "viewer"}, headers=h).status_code == 403
    assert client.delete(url, headers=h).status_code == 403
    assert client.post(f"{url}/deactivate", headers=h).status_code == 403


def test_correo_itmaster_reservado(client, cuentas):
    h = cuentas["admin"]
    r = client.post("/api/v1/usuarios", headers=h, json={
        "email": IT_MASTER_EMAIL.upper(), "nombre": "X", "rol": "admin", "password": OTRA})
    assert r.status_code == 403
    r = client.put(f"/api/v1/usuarios/{cuentas['admin_id']}", headers=h, json={"email": IT_MASTER_EMAIL})
    assert r.status_code == 403


def test_itmaster_requiere_clave_actual(client, cuentas):
    url = f"/api/v1/usuarios/{cuentas['it_id']}"
    h = cuentas["it"]
    assert client.put(url, json={"password": OTRA}, headers=h).status_code == 403
    body = dict(zip(("password", "current_password"), (OTRA, _clave())))
    assert client.put(url, json=body, headers=h).status_code == 403
    assert client.put(url, json={"is_active": False}, headers=h).status_code == 400
    assert client.put(url, json={"cargo": "IT"}, headers=h).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("post", "/api/v1/prestamos"),
    ("post", "/api/v1/prestamos/1/aprobar-manual"),
    ("post", "/api/v1/prestamos/1/rechazar"),
    ("post", "/api/v1/prestamos/upload-excel"),
    ("post", "/api/v1/prestamos/candidatos-drive/guardar-validados-100"),
    ("post", "/api/v1/revision-manual/prestamos/1/guardar-borrador"),
    ("get", "/api/v1/revision-manual/prestamos/1/obtener-borrador"),
    ("post", "/api/v1/revision-manual/prestamos/1/confirmar-borrador"),
    ("get", "/api/v1/reportes/dashboard/resumen"),
    ("get", "/api/v1/pagos/con-errores/export"),
])
def test_acciones_reservadas_a_itmaster(client, cuentas, method, path):
    r = client.request(method, path, headers=cuentas["admin"], json={} if method == "post" else None)
    assert r.status_code == 403, r.text


def test_itmaster_accede_a_reportes(client, cuentas):
    r = client.get("/api/v1/pagos/con-errores/export", headers=cuentas["it"])
    assert r.status_code == 200, r.text


def test_admin_no_cambia_monto_ni_rechaza(client, cuentas, prestamo_id):
    url = f"/api/v1/prestamos/{prestamo_id}"
    h = cuentas["admin"]
    assert client.put(url, json={"total_financiamiento": 900}, headers=h).status_code == 403
    assert client.put(url, json={"estado": "RECHAZADO"}, headers=h).status_code == 403


def test_reglas_de_cambio_de_prestamo():
    assert transicion_estado_permitida("APROBADO", "LIQUIDADO")
    assert transicion_estado_permitida("APROBADO", "APROBADO")
    assert not transicion_estado_permitida("DRAFT", "APROBADO")
    assert not transicion_estado_permitida("APROBADO", "RECHAZADO")
    prestamo = SimpleNamespace(estado="APROBADO", cliente_id=1, total_financiamiento=Decimal("500"))
    admin = SimpleNamespace(email="otro@test.local", rol="admin")
    it = SimpleNamespace(email=IT_MASTER_EMAIL, rol="admin")
    assert_cambios_prestamo_permitidos(admin, prestamo, estado="LIQUIDADO", total_financiamiento=500.0)
    with pytest.raises(HTTPException):
        assert_cambios_prestamo_permitidos(admin, prestamo, cliente_id=2)
    assert_cambios_prestamo_permitidos(it, prestamo, estado="RECHAZADO", total_financiamiento=1)


def test_parrafo_ignora_imagenes_y_enlaces_inseguros():
    p = Paragraph('<img src="/etc/passwd"/>hola')
    assert p.getPlainText() == "hola"
    p = Paragraph('<a href="javascript:alert(1)">x</a>')
    assert all("javascript" not in href for f in p.frags for _, href in (f.link or []))
    assert Paragraph(pdf_text("A & <b>B</b>")).getPlainText() == "A & <b>B</b>"
    assert Paragraph("<b>roto").getPlainText() == "<b>roto"


def test_reportlab_no_carga_recursos_remotos():
    from reportlab.lib.utils import open_for_read

    with pytest.raises(IOError):
        open_for_read("https://example.com/logo.png")


def test_recibo_muestra_datos_como_texto():
    import fitz

    from app.services.cobros.recibo_pdf import generar_recibo_pago_reportado

    pdf = generar_recibo_pago_reportado(
        "REF1", "Juan & <b>Perez", "", "V", "12345678", "Banco <X>", "100", "OP<1>",
        fecha_pago=date(2026, 1, 1), numero_cuota=1, saldo_inicial="200", saldo_final="100",
        estado_cuota="PAGADO", moneda="USD",
    )
    texto = "".join(page.get_text() for page in fitz.open(stream=pdf, filetype="pdf"))
    assert "Juan & <b>Perez" in texto


def test_logo_remoto_no_accede_a_red_interna():
    from app.services.carta_cobranza_pdf import _validar_url_publica

    for url in ("http://127.0.0.1/x.png", "http://169.254.169.254/latest", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            _validar_url_publica(url)


def test_html_de_correo_se_limpia():
    html = (
        '<meta http-equiv="refresh" content="0;url=http://x"><script>alert(1)</script>'
        '<iframe src="file:///etc/passwd"></iframe><img src="http://169.254.169.254/a">'
        '<p onclick="x()" style="background:url(http://evil/a)">Hola</p>'
        '<a href="javascript:alert(1)">l</a><img src="data:image/png;base64,AAAA">'
        "<style>@import url(http://evil/b); .a{color:red}</style>"
    )
    out = sanitize_html_for_pdf(html)
    for bad in ("script", "iframe", "169.254", "onclick", "evil", "javascript", "refresh", "@import"):
        assert bad not in out
    assert "Hola" in out and ".a{color:red}" in out and "data:image/png;base64,AAAA" in out


def test_xhtml2pdf_aislado_genera_pdf():
    buf = io.BytesIO()
    create_pdf_xhtml2pdf('<html><body><img src="/etc/passwd"><p>ok</p></body></html>', buf)
    assert buf.getvalue().startswith(b"%PDF")
