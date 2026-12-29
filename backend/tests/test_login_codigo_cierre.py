# -*- coding: utf-8 -*-
"""Login con código por correo y cierre diario de sesiones."""
import json
import os
import sys
import uuid
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from app.main import app
from app.api.v1.endpoints.auth import routes as auth_routes
from app.core import email as mail
from app.core import staff_login_code as codigo_mod
from app.core import staff_session_schedule as horario
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.deps import invalidate_auth_user_cache
from app.core.security import create_access_token, decode_token, get_password_hash
from app.core.session_revocation import revoke_all
from app.models.auditoria import Auditoria
from app.models.configuracion import Configuracion
from app.models.user import User


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def buzon(monkeypatch):
    auth_routes._LOGIN_ATTEMPTS.clear()
    auth_routes._LOGIN_FAILURES_BY_EMAIL.clear()
    invalidate_auth_user_cache()
    monkeypatch.setattr(settings, "AUTH_2FA_EMAIL_ENABLED", True)
    enviados = []

    def _fake(destino, codigo):
        enviados.append((destino, codigo))
        return True

    monkeypatch.setattr(codigo_mod, "enviar_codigo", _fake)
    return enviados


@pytest.fixture
def crear_usuario():
    db = SessionLocal()
    ids = []

    def _crear(rol="admin"):
        tag = uuid.uuid4().hex[:10]
        clave = f"Clave-{uuid.uuid4().hex[:12]}!"
        u = User(
            email=f"cod-{tag}@example.com",
            cedula=f"COD{tag}",
            password_hash=get_password_hash(clave),
            nombre="Codigo",
            rol=rol,
            is_active=True,
        )
        db.add(u)
        db.commit()
        ids.append(u.id)
        return u.id, u.email, clave

    yield _crear
    for uid in ids:
        db.query(User).filter(User.id == uid).delete()
        db.query(Configuracion).filter(
            Configuracion.clave.in_([f"auth_codigo:u{uid}", f"auth_sesion:u{uid}"])
        ).delete(synchronize_session=False)
    db.commit()
    db.close()


def _login(client, email, clave):
    return client.post("/api/v1/auth/login", json={"email": email, "password": clave})


def _verificar(client, desafio, codigo):
    return client.post("/api/v1/auth/login/verificar", json={"desafio": desafio, "codigo": codigo})


def _otro(codigo):
    return f"{(int(codigo) + 1) % 1_000_000:06d}"


def _editar_desafio(uid, **cambios):
    db = SessionLocal()
    row = db.get(Configuracion, f"auth_codigo:u{uid}")
    data = json.loads(row.valor)
    data.update(cambios)
    row.valor = json.dumps(data)
    db.commit()
    db.close()


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_login_exige_codigo(client, crear_usuario, buzon):
    uid, email, clave = crear_usuario()
    r = _login(client, email, clave)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["requiere_codigo"] is True
    assert "access_token" not in body
    destino, codigo = buzon[-1]
    assert destino == email

    db = SessionLocal()
    assert codigo not in json.loads(db.get(Configuracion, f"auth_codigo:u{uid}").valor)["c"]
    db.close()

    assert _verificar(client, body["desafio"], _otro(codigo)).status_code == 401
    r = _verificar(client, body["desafio"], codigo)
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/auth/me", headers=_bearer(r.json()["access_token"])).status_code == 200
    assert _verificar(client, body["desafio"], codigo).status_code == 401

    db = SessionLocal()
    filas = db.query(Auditoria).filter(Auditoria.usuario_id == uid, Auditoria.entidad == "auth").all()
    assert filas and all(codigo not in (f.detalles or "") for f in filas)
    db.close()


def test_codigo_bloqueado_tras_intentos(client, crear_usuario, buzon):
    _, email, clave = crear_usuario()
    desafio = _login(client, email, clave).json()["desafio"]
    codigo = buzon[-1][1]
    for _ in range(codigo_mod.MAX_INTENTOS):
        assert _verificar(client, desafio, _otro(codigo)).status_code == 401
    assert _verificar(client, desafio, codigo).status_code == 401


def test_codigo_vencido(client, crear_usuario, buzon):
    uid, email, clave = crear_usuario()
    desafio = _login(client, email, clave).json()["desafio"]
    _editar_desafio(uid, exp=0)
    assert _verificar(client, desafio, buzon[-1][1]).status_code == 401


def test_cambio_de_clave_invalida_desafio(client, crear_usuario, buzon):
    uid, email, clave = crear_usuario()
    desafio = _login(client, email, clave).json()["desafio"]
    db = SessionLocal()
    revoke_all(db, f"u{uid}")
    db.commit()
    db.close()
    assert _verificar(client, desafio, buzon[-1][1]).status_code == 401


def test_reenvio(client, crear_usuario, buzon):
    uid, email, clave = crear_usuario()
    desafio = _login(client, email, clave).json()["desafio"]
    assert client.post("/api/v1/auth/login/reenviar", json={"desafio": desafio}).status_code == 429
    _editar_desafio(uid, enviado=0)
    r = client.post("/api/v1/auth/login/reenviar", json={"desafio": desafio})
    assert r.status_code == 200, r.text
    nuevo = r.json()["desafio"]
    assert _verificar(client, desafio, buzon[-1][1]).status_code == 401
    assert _verificar(client, nuevo, buzon[-1][1]).status_code == 200


def test_limite_de_envios(client, crear_usuario):
    _, email, clave = crear_usuario()
    for _ in range(codigo_mod.MAX_ENVIOS_VENTANA):
        assert _login(client, email, clave).status_code == 200
    assert _login(client, email, clave).status_code == 429


def test_fallo_de_envio(client, crear_usuario, monkeypatch):
    _, email, clave = crear_usuario()
    monkeypatch.setattr(codigo_mod, "enviar_codigo", lambda *_: False)
    assert _login(client, email, clave).status_code == 424


_ENVIAR_REAL = codigo_mod.enviar_codigo


@pytest.mark.parametrize("destino", ["itmaster@rapicreditca.com", "cobranza@rapicreditca.com"])
def test_envio_directo_sin_copias(monkeypatch, destino):
    capturas = []
    cfg = {"smtp_host": "smtp.example.com", "smtp_user": "envios@example.com", "smtp_password": uuid.uuid4().hex}
    monkeypatch.setattr(codigo_mod, "_config_smtp", lambda: cfg)
    monkeypatch.setattr(mail, "_smtp_deliver", lambda **kw: capturas.append(kw) or {})
    assert _ENVIAR_REAL(destino, "123456")
    assert capturas[0]["all_recipients"] == [destino]
    assert capturas[0]["from_addr"] == "envios@example.com"
    import email
    from email import policy

    mensaje = email.message_from_bytes(capturas[0]["msg_bytes"], policy=policy.default)
    cuerpo = mensaje.get_body(preferencelist=("plain",)).get_content()
    assert "123456" in cuerpo
    assert mensaje["To"] == destino
    assert b"\r\n" in capturas[0]["msg_bytes"]


def _caracas(h, m=0, dia=29):
    return datetime(2099, 12, dia, h, m, tzinfo=horario.ZONA)


def test_proximo_cierre():
    assert horario.proximo_cierre(_caracas(9)) == int(_caracas(22).timestamp())
    assert horario.proximo_cierre(_caracas(22)) == int(_caracas(22, dia=30).timestamp())
    assert horario.proximo_cierre(_caracas(3)) == int(_caracas(22).timestamp())


@pytest.fixture
def reloj(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_CIERRE_DIARIO_ENABLED", True)
    estado = {"t": _caracas(10)}
    monkeypatch.setattr(horario, "ahora", lambda: estado["t"])
    return estado


def _sesion(client, buzon, email, clave):
    desafio = _login(client, email, clave).json()["desafio"]
    r = _verificar(client, desafio, buzon[-1][1])
    assert r.status_code == 200, r.text
    return r.json()


def test_cierre_a_las_22(client, crear_usuario, buzon, reloj):
    _, email, clave = crear_usuario("admin")
    sesion = _sesion(client, buzon, email, clave)
    cierre = int(_caracas(22).timestamp())
    acceso = decode_token(sesion["access_token"])
    assert acceso["sx"] == cierre and acceso["exp"] <= cierre
    assert decode_token(sesion["refresh_token"])["sx"] == cierre
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": sesion["refresh_token"]})
    assert decode_token(r.json()["access_token"])["sx"] == cierre

    reloj["t"] = _caracas(22)
    assert client.get("/api/v1/auth/me", headers=_bearer(sesion["access_token"])).status_code == 401
    assert client.post("/api/v1/auth/refresh", json={"refresh_token": sesion["refresh_token"]}).status_code == 401


@pytest.mark.parametrize("rol", ["admin", "manager", "viewer"])
def test_noche_bloquea_otros_roles(client, crear_usuario, buzon, reloj, rol):
    _, email, clave = crear_usuario(rol)
    reloj["t"] = _caracas(23)
    assert _login(client, email, clave).status_code == 403
    assert not buzon
    reloj["t"] = _caracas(6, dia=30)
    assert _login(client, email, clave).status_code == 200


def test_operador_entra_de_noche(client, crear_usuario, buzon, reloj):
    _, email, clave = crear_usuario("operator")
    reloj["t"] = _caracas(23)
    sesion = _sesion(client, buzon, email, clave)
    assert decode_token(sesion["access_token"])["sx"] == int(_caracas(22, dia=30).timestamp())
    assert client.get("/api/v1/auth/me", headers=_bearer(sesion["access_token"])).status_code == 200


def test_token_sin_cierre_rechazado(client, crear_usuario, reloj):
    _, email, _ = crear_usuario()
    assert client.get("/api/v1/auth/me", headers=_bearer(create_access_token(email))).status_code == 401
