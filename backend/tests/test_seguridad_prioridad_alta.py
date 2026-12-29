# -*- coding: utf-8 -*-
"""Regresiones de seguridad: enlaces públicos, permisos de escritura y secretos en auditoría."""
import json
import os
import sys
import uuid
from datetime import date
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import SessionLocal
from app.core.rol_normalization import canonical_rol
from app.core.security import create_access_token
from app.core.write_permissions import enforce_write_permission, roles_allowed_to_write
from app.middleware.audit_helpers import redact_body_for_audit, redact_detalles_text
from app.models.cliente import Cliente
from app.models.prestamo import Prestamo
from app.models.user import User


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def staff():
    db = SessionLocal()
    users = {}
    for rol in ("admin", "manager", "operator", "viewer", "desconocido"):
        tag = uuid.uuid4().hex[:10]
        u = User(
            email=f"sec-{rol}-{tag}@test.local",
            cedula=f"SEC{tag}",
            password_hash="x",
            nombre=f"Sec {rol}",
            rol=rol,
            is_active=True,
        )
        db.add(u)
        users[rol] = u
    db.commit()
    headers = {
        rol: {"Authorization": f"Bearer {create_access_token(u.email)}"} for rol, u in users.items()
    }
    yield headers
    for u in users.values():
        db.delete(u)
    try:
        db.commit()
    except Exception:
        db.rollback()
    db.close()


@pytest.fixture(scope="module")
def cedula_cliente():
    db = SessionLocal()
    cedula = f"V{uuid.uuid4().int % 10**8:08d}"
    c = Cliente(
        cedula=cedula,
        nombres="Maria Gonzalez",
        telefono="04140000003",
        email="maria.seguridad@example.com",
        direccion="Calle Test",
        fecha_nacimiento=date(1985, 5, 15),
        ocupacion="Test",
        estado="ACTIVO",
        usuario_registro="test@test.local",
        notas="",
    )
    db.add(c)
    db.commit()
    db.add(
        Prestamo(
            cliente_id=c.id,
            cedula=cedula,
            nombres=c.nombres,
            total_financiamiento=Decimal("500.00"),
            fecha_requerimiento=date.today(),
            modalidad_pago="MENSUAL",
            numero_cuotas=6,
            cuota_periodo=Decimal("100.00"),
            producto="TEST",
            estado="APROBADO",
            analista="test@test.local",
        )
    )
    db.commit()
    db.close()
    return cedula


def test_estado_cuenta_sin_codigo_ya_no_existe(client, cedula_cliente):
    r = client.post("/api/v1/estado-cuenta/public/solicitar-estado-cuenta", json={"cedula": cedula_cliente})
    assert r.status_code in (404, 405)


def test_estado_cuenta_validar_cedula_no_expone_datos(client, cedula_cliente):
    r = client.get("/api/v1/estado-cuenta/public/validar-cedula", params={"cedula": cedula_cliente})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert "nombre" not in data and "email" not in data
    assert "maria" not in r.text.lower()


def test_cobros_validar_cedula_enmascara_nombre(client, cedula_cliente, staff, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "COBROS_PUBLICO_OTP_DISABLED", True)
    url = "/api/v1/cobros/public/validar-cedula"
    publico = client.get(url, params={"cedula": cedula_cliente}).json()
    assert publico["ok"] is True, publico
    assert "***" in publico["nombre"]
    assert "gonzalez" not in publico["nombre"].lower()

    sin_token = client.get(url, params={"cedula": cedula_cliente, "origen": "infopagos"}).json()
    assert "***" in sin_token["nombre"]

    viewer = client.get(
        url, params={"cedula": cedula_cliente, "origen": "infopagos"}, headers=staff["viewer"]
    ).json()
    assert "***" in viewer["nombre"]

    interno = client.get(
        url, params={"cedula": cedula_cliente, "origen": "infopagos"}, headers=staff["operator"]
    ).json()
    assert "gonzalez" in interno["nombre"].lower()


def test_infopagos_rechaza_viewer(client, staff):
    r = client.post(
        "/api/v1/cobros/public/infopagos/enviar-reporte",
        headers=staff["viewer"],
        data={
            "tipo_cedula": "V",
            "numero_cedula": "12345678",
            "fecha_pago": date.today().isoformat(),
            "institucion_financiera": "Banco",
            "numero_operacion": "123",
            "monto": "10",
        },
    )
    assert r.status_code == 403


@pytest.mark.parametrize(
    "method,path",
    [
        ("DELETE", "/api/v1/revision-manual/prestamos/999999"),
        ("POST", "/api/v1/pagos"),
        ("PUT", "/api/v1/clientes/999999"),
        ("POST", "/api/v1/cobros/pagos-reportados/999999/aprobar"),
        ("PUT", "/api/v1/configuracion/email/configuracion"),
        ("PUT", "/api/v1/configuracion/general"),
    ],
)
def test_viewer_no_puede_escribir(client, staff, method, path):
    for rol in ("viewer", "desconocido"):
        r = client.request(method, path, headers=staff[rol], json={})
        assert r.status_code == 403, (rol, path, r.status_code)


def test_operador_no_cambia_configuracion_ni_cobros(client, staff):
    assert client.put(
        "/api/v1/configuracion/email/configuracion", headers=staff["operator"], json={}
    ).status_code == 403
    assert client.put(
        "/api/v1/configuracion/general", headers=staff["manager"], json={}
    ).status_code == 403
    assert client.post(
        "/api/v1/cobros/pagos-reportados/999999/aprobar", headers=staff["operator"]
    ).status_code == 403
    assert client.get(
        "/api/v1/configuracion/informe-pagos/google/authorize", headers=staff["operator"]
    ).status_code == 403


def test_roles_operativos_conservan_acceso(client, staff):
    r = client.delete("/api/v1/revision-manual/prestamos/99999999", headers=staff["operator"])
    assert r.status_code == 404
    r = client.delete("/api/v1/revision-manual/prestamos/99999999", headers=staff["manager"])
    assert r.status_code == 403
    r = client.delete("/api/v1/cobros/pagos-reportados/99999999", headers=staff["manager"])
    assert r.status_code == 404
    r = client.delete("/api/v1/clientes/99999999", headers=staff["operator"])
    assert r.status_code == 404
    assert client.get("/api/v1/configuracion/general", headers=staff["viewer"]).status_code == 200


def test_politica_de_escritura():
    assert roles_allowed_to_write("GET", "/api/v1/pagos") is None
    assert roles_allowed_to_write("POST", "/api/v1/prestamos/cuotas/by-prestamo-ids") is None
    enforce_write_permission("operator", "POST", "/api/v1/configuracion/ai/chat")
    enforce_write_permission("operator", "DELETE", "/api/v1/revision-manual/prestamos/5/cuotas/2")
    enforce_write_permission("admin", "POST", "/admin/tasas-cambio/guardar")
    with pytest.raises(HTTPException):
        enforce_write_permission("manager", "POST", "/admin/tasas-cambio/guardar")
    assert canonical_rol("algo-raro") == "viewer"


def test_lectura_usuarios_y_correo_solo_admin(client, staff):
    rutas = (
        "/api/v1/usuarios",
        "/api/v1/usuarios/kpis",
        "/api/v1/configuracion/email/configuracion",
        "/api/v1/configuracion/email/cuentas",
    )
    for path in rutas:
        assert client.get(path, headers=staff["viewer"]).status_code == 403, path
        assert client.get(path, headers=staff["operator"]).status_code == 403, path
        assert client.get(path, headers=staff["admin"]).status_code == 200, path


def test_recibo_publico_rechaza_token_en_query(client):
    r = client.get(
        "/api/v1/estado-cuenta/public/recibo-cuota",
        params={"prestamo_id": 1, "cuota_id": 1, "token": "jwt-en-url"},
    )
    assert r.status_code == 401
    r = client.get(
        "/api/v1/estado-cuenta/public/recibo-pago",
        params={"pago_id": 1, "token": "jwt-en-url"},
    )
    assert r.status_code == 401
    r = client.get(
        "/api/v1/estado-cuenta/public/comprobante-imagen",
        params={"pago_id": 1, "comprobante_id": "a" * 32, "token": "jwt-en-url"},
    )
    assert r.status_code == 401
    r = client.get(
        "/api/v1/cobros/public/recibo",
        params={"pago_id": 1, "token": "jwt-en-url"},
    )
    assert r.status_code == 401


def test_auditoria_oculta_claves_de_configuracion():
    campos = ("openai_api_key", "openrouter_api_key", "google_oauth_client_secret", "google_credentials_json")
    valores = {campo: f"valor-ficticio-{n}" for n, campo in enumerate(campos)}
    cuenta = {"smtp_host": "smtp.test", "smtp_" + "password": "valor-ficticio-smtp"}
    body = {**valores, "cuentas": [cuenta], "max_tokens": 100}
    ficticios = [*valores.values(), "valor-ficticio-smtp"]

    out = redact_body_for_audit("/api/v1/configuracion/ai", body)
    dumped = json.dumps(out)
    for v in ficticios:
        assert v not in dumped
    assert out["cuentas"][0]["smtp_host"] == "smtp.test"
    assert out["max_tokens"] == 100

    legacy = json.dumps({"_usuario_email": "a@b.c", **body})
    clean = redact_detalles_text(legacy)
    for v in ficticios:
        assert v not in clean
    assert json.loads(clean)["_usuario_email"] == "a@b.c"

    anidado = json.dumps({"campo": "valor-ficticio-anidado"})
    truncado = json.dumps({"_usuario_email": "a@b.c", campos[3]: anidado})[:-4]
    assert "valor-ficticio-anidado" not in redact_detalles_text(truncado)
