# -*- coding: utf-8 -*-
"""Regresiones de seguridad de prioridad media y baja."""
import os
import sys
import time
import uuid
from datetime import date
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

from app.main import app
from app.api.v1.endpoints.auth import routes as auth_routes
from app.api.v1.endpoints.cobros_publico import routes as cobros_routes
from app.api.v1.endpoints.estado_cuenta_publico import routes as ec_routes
from app.api.v1.endpoints.finiquito import routes as finiquito_routes
from app.core import client_ip, cobros_public_rate_limit, crypto
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.deps import invalidate_auth_user_cache
from app.core.security import create_access_token, decode_token, get_password_hash
from app.models.cliente import Cliente
from app.models.cobros_publico_codigo import CobrosPublicoCodigo
from app.models.prestamo import Prestamo
from app.models.user import User
from app.schemas.usuario import UserCreate
from app.utils.svg_sanitizer import sanitize_svg


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_limits():
    auth_routes._LOGIN_ATTEMPTS.clear()
    auth_routes._LOGIN_FAILURES_BY_EMAIL.clear()
    cobros_public_rate_limit._identity_attempts.clear()
    cobros_public_rate_limit._validar_attempts.clear()
    cobros_public_rate_limit._estado_cuenta_verificar_attempts.clear()
    cobros_public_rate_limit._cobros_public_solicitar_attempts.clear()
    cobros_public_rate_limit._cobros_public_verificar_attempts.clear()
    invalidate_auth_user_cache()


def _clave() -> str:
    return f"Clave-{uuid.uuid4().hex[:12]}!"


@pytest.fixture
def usuario():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:10]
    clave = _clave()
    u = User(
        email=f"med-{tag}@example.com",
        cedula=f"MED{tag}",
        password_hash=get_password_hash(clave),
        nombre="Medio",
        rol="admin",
        is_active=True,
    )
    db.add(u)
    db.commit()
    yield u.id, u.email, clave
    db.query(User).filter(User.id == u.id).delete()
    db.commit()
    db.close()


@pytest.fixture
def cedula_cliente():
    db = SessionLocal()
    cedula = f"V{uuid.uuid4().int % 9 * 10**7 + uuid.uuid4().int % 10**7 + 10**7}"
    c = Cliente(
        cedula=cedula,
        nombres="Laura Medina",
        telefono="04140000004",
        email="laura.media@example.com",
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


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _login(client, email, clave, **extra):
    r = client.post("/api/v1/auth/login", json={"email": email, "password": clave, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _request(headers: dict, peer="10.0.0.1") -> Request:
    return Request(
        {
            "type": "http",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": (peer, 1234),
        }
    )


@pytest.mark.parametrize("path", ["db", "gemini", "cobros", "gemini-live", "integrity", "detailed", "clientes-stats-diagnostico"])
def test_diagnosticos_requieren_admin(client, path):
    assert client.get(f"/api/v1/health/{path}").status_code in (401, 403)


def test_health_basico_publico_y_cabeceras(client, usuario):
    r = client.get("/api/v1/health/")
    assert r.status_code == 200
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "max-age" in r.headers["Strict-Transport-Security"]
    assert client.get("/health/gemini").status_code in (401, 403)
    admin = _bearer(create_access_token(usuario[1]))
    assert client.get("/api/v1/health/db", headers=admin).status_code == 200


def test_ip_cliente_firmada(monkeypatch):
    secreto = uuid.uuid4().hex
    monkeypatch.setattr(settings, "CLIENT_IP_PROXY_SECRET", secreto)
    falsificada = _request({"x-forwarded-for": "1.1.1.1, 8.8.8.8, 10.0.0.2"})
    assert client_ip.resolve_client_ip(falsificada) == "8.8.8.8"

    ts = str(int(time.time()))
    firmada = {
        "x-client-ip": "9.9.9.9",
        "x-client-ip-ts": ts,
        "x-client-ip-sig": client_ip.sign_client_ip("9.9.9.9", ts, secreto),
        "cf-connecting-ip": "8.8.4.4",
    }
    assert client_ip.resolve_client_ip(_request(firmada)) == "9.9.9.9"
    assert client_ip.resolve_client_ip(_request({**firmada, "x-client-ip": "1.0.0.1"})) == "8.8.4.4"


def test_bloqueo_por_cuenta(client, usuario):
    _, email, clave = usuario
    for i in range(auth_routes._LOGIN_FAILURES_MAX):
        r = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": _clave()},
            headers={"X-Forwarded-For": f"8.8.8.{i}"},
        )
        assert r.status_code == 401
    r = client.post("/api/v1/auth/login", json={"email": email, "password": clave})
    assert r.status_code == 429


def test_logout_revoca_solo_esa_sesion(client, usuario):
    _, email, clave = usuario
    a = _login(client, email, clave)
    b = _login(client, email, clave)
    assert a["expires_in"] == settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    assert decode_token(a["refresh_token"])["rm"] is False
    assert client.get("/api/v1/auth/me", headers=_bearer(a["access_token"])).status_code == 200

    r = client.post("/api/v1/auth/logout", json={"refresh_token": a["refresh_token"]})
    assert r.status_code == 200
    assert client.get("/api/v1/auth/me", headers=_bearer(a["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": a["refresh_token"]}).status_code == 401
    assert client.get("/api/v1/auth/me", headers=_bearer(b["access_token"])).status_code == 200
    assert client.post("/api/v1/auth/logout").status_code == 200


def test_refresh_conserva_recordarme(client, usuario):
    _, email, clave = usuario
    s = _login(client, email, clave, remember=True)
    assert s["expires_in"] == settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": s["refresh_token"]})
    assert r.status_code == 200
    nuevo = decode_token(r.json()["refresh_token"])
    assert nuevo["rm"] is True
    assert nuevo["sid"] == decode_token(s["refresh_token"])["sid"]


def test_cambio_de_clave_revoca_sesiones(client, usuario):
    uid, email, clave = usuario
    s = _login(client, email, clave)
    r = client.put(
        f"/api/v1/usuarios/{uid}",
        json={"password": _clave()},
        headers=_bearer(s["access_token"]),
    )
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/auth/me", headers=_bearer(s["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": s["refresh_token"]}).status_code == 401


def test_admin_env_desactivado_en_bd_no_entra(client, usuario, monkeypatch):
    uid, email, clave = usuario
    s = _login(client, email, clave)
    monkeypatch.setattr(settings, "ADMIN_EMAIL", email)
    db = SessionLocal()
    db.query(User).filter(User.id == uid).update({"is_active": False})
    db.commit()
    db.close()
    invalidate_auth_user_cache()
    assert client.get("/api/v1/auth/me", headers=_bearer(s["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": s["refresh_token"]}).status_code == 401


def test_estado_cuenta_limite_por_cedula(client, cedula_cliente):
    codigos = []
    for i in range(9):
        r = client.post(
            "/api/v1/estado-cuenta/public/verificar-codigo",
            json={"cedula": cedula_cliente, "codigo": "000000"},
            headers={"X-Forwarded-For": f"8.8.4.{i}"},
        )
        codigos.append(r.status_code)
    assert codigos[:8] == [200] * 8
    assert codigos[8] == 429


def test_estado_cuenta_interno_exige_usuario_activo():
    db = SessionLocal()
    try:
        req = _request({"authorization": f"Bearer {create_access_token('nadie@example.com')}"})
        assert ec_routes._is_internal_staff_request(req, db) is False
    finally:
        db.close()


def test_cobros_exige_otp(client, cedula_cliente, usuario, monkeypatch):
    monkeypatch.setattr(settings, "COBROS_PUBLICO_OTP_DISABLED", False)
    enviados = []
    monkeypatch.setattr(cobros_routes, "get_email_activo_servicio", lambda *_: True)
    monkeypatch.setattr(cobros_routes, "send_email", lambda to, *a, **k: (enviados.append(to) or True, None))
    base = "/api/v1/cobros/public"

    r = client.get(f"{base}/validar-cedula", params={"cedula": cedula_cliente}).json()
    assert r["ok"] is False and r["requiere_codigo"] is True

    archivo = {"comprobante": ("c.png", b"no-es-imagen", "image/png")}
    datos = {"tipo_cedula": "V", "numero_cedula": cedula_cliente[1:]}
    r = client.post(f"{base}/digitalizar-comprobante", data=datos, files=archivo).json()
    assert r["ok"] is False and "verificar" in r["error"]

    r = client.post(f"{base}/solicitar-codigo-reporte", json={"cedula": cedula_cliente}).json()
    assert r["ok"] is True, r
    assert enviados == [["laura.media@example.com"]]
    assert "***" in r["email_enmascarado"]

    db = SessionLocal()
    codigo = db.query(CobrosPublicoCodigo).filter_by(cedula_normalizada=cedula_cliente).one().codigo
    db.close()
    r = client.post(f"{base}/verificar-codigo-reporte", json={"cedula": cedula_cliente, "codigo": codigo}).json()
    assert r["ok"] is True, r
    token = r["access_token"]
    r = client.get(f"{base}/validar-cedula", params={"cedula": cedula_cliente}, headers=_bearer(token)).json()
    assert r["ok"] is True

    for cabecera in (_bearer(token), _bearer(create_access_token(usuario[1]))):
        r = client.post(f"{base}/digitalizar-comprobante", data=datos, files=archivo, headers=cabecera).json()
        assert "verificar su correo" not in (r.get("error") or "")


def test_cifrado_sin_encryption_key(monkeypatch):
    monkeypatch.setattr(settings, "ENCRYPTION_KEY", None)
    monkeypatch.setattr(crypto.EncryptionManager, "_cipher", None)
    cifrado = crypto.encrypt_value("valor-ficticio")
    assert b"valor-ficticio" not in cifrado
    monkeypatch.setattr(settings, "ENCRYPTION_KEY", crypto.generate_encryption_key())
    monkeypatch.setattr(crypto.EncryptionManager, "_cipher", None)
    assert crypto.decrypt_value(cifrado) == "valor-ficticio"


def test_svg_saneado():
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)">'
        b"<script>alert(1)</script><a href=\"javascript:alert(1)\"><rect width=\"1\" height=\"1\"/></a></svg>"
    )
    limpio = sanitize_svg(svg)
    assert b"script" not in limpio and b"onload" not in limpio
    assert b"rect" in limpio


def test_rutas_inseguras_eliminadas(client):
    assert client.post("/api/v1/api/v1/auth/login", json={}).status_code in (404, 405)
    assert client.post("/api/v1/auth/admin/reset-password", json={}).status_code in (404, 405)


def test_clave_minima():
    with pytest.raises(ValidationError):
        UserCreate(email="a@example.com", nombre="A", password="x" * 7)


def test_finiquito_registro_exige_correo_registrado(client, cedula_cliente, monkeypatch):
    monkeypatch.setattr(finiquito_routes, "FINIQUITO_PORTAL_PUBLICO_ACTIVO", True)
    url = "/api/v1/finiquito/public/registro"
    r = client.post(url, json={"cedula": cedula_cliente, "email": "otro@example.com"})
    assert r.status_code == 400
