# -*- coding: utf-8 -*-
"""Solo itmaster puede consultar la clave vigente de un usuario."""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from app.main import app
from app.core.database import SessionLocal
from app.core.security import create_access_token, get_password_hash
from app.core.usuario_password import asignar_password
from app.models.user import User


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _headers(email: str) -> dict:
    return {"Authorization": f"Bearer {create_access_token(email)}"}


@pytest.fixture
def usuarios():
    db = SessionLocal()
    creados = []

    def _crear(email: str, rol: str, password: str | None):
        u = User(
            email=email,
            cedula=f"CV{uuid.uuid4().hex[:10]}",
            password_hash=get_password_hash(password or "SinCopia-123"),
            nombre="Clave Vigente",
            rol=rol,
            is_active=True,
        )
        if password:
            asignar_password(u, password)
        db.add(u)
        db.commit()
        db.refresh(u)
        creados.append(u.id)
        return u

    yield _crear
    for uid in creados:
        db.query(User).filter(User.id == uid).delete()
    db.commit()
    db.close()


def test_solo_itmaster_ve_clave_vigente(client, usuarios):
    tag = uuid.uuid4().hex[:8]
    clave = f"Clave-{tag}!"
    objetivo = usuarios(f"obj-{tag}@example.com", "operator", clave)
    admin = usuarios(f"admin-{tag}@example.com", "admin", f"Admin-{tag}!")
    operador = usuarios(f"ope-{tag}@example.com", "operator", f"Ope-{tag}!")

    db = SessionLocal()
    itmaster = db.query(User).filter(User.email == "itmaster@rapicreditca.com").first()
    creado_itmaster = False
    rol_previo = None
    activo_previo = None
    if itmaster is None:
        itmaster = usuarios("itmaster@rapicreditca.com", "admin", f"Itm-{tag}!")
        creado_itmaster = True
    else:
        rol_previo = itmaster.rol
        activo_previo = itmaster.is_active
        itmaster.rol = "admin"
        itmaster.is_active = True
        db.commit()
    db.close()

    path = f"/api/v1/usuarios/{objetivo.id}/clave-vigente"
    assert client.get(path, headers=_headers(admin.email)).status_code == 403
    assert client.get(path, headers=_headers(operador.email)).status_code == 403

    r = client.get(path, headers=_headers("itmaster@rapicreditca.com"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["disponible"] is True
    assert body["password"] == clave

    listado = client.get("/api/v1/usuarios", headers=_headers(admin.email))
    assert listado.status_code == 200
    assert clave not in listado.text
    assert "password_cifrado" not in listado.text

    db = SessionLocal()
    if creado_itmaster:
        db.query(User).filter(User.email == "itmaster@rapicreditca.com").delete()
    elif rol_previo is not None:
        fila = db.query(User).filter(User.email == "itmaster@rapicreditca.com").first()
        if fila is not None:
            fila.rol = rol_previo
            fila.is_active = activo_previo
    db.commit()
    db.close()


def test_crear_y_cambiar_clave_queda_visible_para_itmaster(client, usuarios):
    tag = uuid.uuid4().hex[:8]
    admin = usuarios(f"adm2-{tag}@example.com", "admin", f"Admin-{tag}!")
    db = SessionLocal()
    existente = db.query(User).filter(User.email == "itmaster@rapicreditca.com").first()
    creado = existente is None
    rol_previo = None if existente is None else existente.rol
    activo_previo = None if existente is None else existente.is_active
    if existente is None:
        usuarios("itmaster@rapicreditca.com", "admin", f"Itm-{tag}!")
    else:
        existente.rol = "admin"
        existente.is_active = True
        db.commit()
    db.close()

    clave = f"Nueva-{tag}!"
    creado_user = client.post(
        "/api/v1/usuarios",
        headers=_headers(admin.email),
        json={
            "email": f"nuevo-{tag}@example.com",
            "nombre": "Nuevo",
            "apellido": "Usuario",
            "rol": "operator",
            "password": clave,
            "is_active": True,
        },
    )
    assert creado_user.status_code == 200, creado_user.text
    uid = creado_user.json()["id"]
    usuarios_ids_extra = uid

    vista = client.get(
        f"/api/v1/usuarios/{uid}/clave-vigente",
        headers=_headers("itmaster@rapicreditca.com"),
    )
    assert vista.status_code == 200, vista.text
    assert vista.json()["password"] == clave

    otra = f"Otra-{tag}!"
    cambio = client.put(
        f"/api/v1/usuarios/{uid}",
        headers=_headers(admin.email),
        json={"password": otra},
    )
    assert cambio.status_code == 200, cambio.text
    vista2 = client.get(
        f"/api/v1/usuarios/{uid}/clave-vigente",
        headers=_headers("itmaster@rapicreditca.com"),
    )
    assert vista2.json()["password"] == otra

    db = SessionLocal()
    db.query(User).filter(User.id == usuarios_ids_extra).delete()
    if creado:
        db.query(User).filter(User.email == "itmaster@rapicreditca.com").delete()
    elif rol_previo is not None:
        fila = db.query(User).filter(User.email == "itmaster@rapicreditca.com").first()
        if fila is not None:
            fila.rol = rol_previo
            fila.is_active = activo_previo
    db.commit()
    db.close()


def test_clave_antigua_sin_copia_no_se_inventa(client, usuarios):
    tag = uuid.uuid4().hex[:8]
    objetivo = usuarios(f"viejo-{tag}@example.com", "viewer", None)
    db = SessionLocal()
    itmaster = db.query(User).filter(User.email == "itmaster@rapicreditca.com").first()
    creado = False
    rol_previo = None
    activo_previo = None
    if itmaster is None:
        itmaster = usuarios("itmaster@rapicreditca.com", "admin", f"Itm-{tag}!")
        creado = True
    else:
        rol_previo = itmaster.rol
        activo_previo = itmaster.is_active
        itmaster.rol = "admin"
        itmaster.is_active = True
        db.commit()
    db.close()

    r = client.get(
        f"/api/v1/usuarios/{objetivo.id}/clave-vigente",
        headers=_headers("itmaster@rapicreditca.com"),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["disponible"] is False
    assert body["password"] is None

    db = SessionLocal()
    if creado:
        db.query(User).filter(User.email == "itmaster@rapicreditca.com").delete()
    elif rol_previo is not None:
        fila = db.query(User).filter(User.email == "itmaster@rapicreditca.com").first()
        if fila is not None:
            fila.rol = rol_previo
            fila.is_active = activo_previo
    db.commit()
    db.close()
