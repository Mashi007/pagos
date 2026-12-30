# -*- coding: utf-8 -*-
"""El borrado de usuarios elimina el registro y no lo deja inactivo."""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.core.security import get_password_hash
from app.core.usuarios_borrado_schema import ensure_usuarios_borrado_schema
from app.main import app
from app.models.registro_cambios import RegistroCambios
from app.models.user import User


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _clave() -> str:
    return f"Clave-{uuid.uuid4().hex[:12]}!"


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _crear_usuario(rol: str = "viewer") -> tuple[int, str, str]:
    db = SessionLocal()
    tag = uuid.uuid4().hex[:10]
    clave = _clave()
    u = User(
        email=f"del-{tag}@example.com",
        cedula=f"DEL{tag}",
        password_hash=get_password_hash(clave),
        nombre=f"Borrar {tag}",
        rol=rol,
        is_active=True,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    uid, email = u.id, u.email
    db.close()
    return uid, email, clave


def _login(client, email, clave):
    r = client.post("/api/v1/auth/login", json={"email": email, "password": clave})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def test_eliminar_usuario_lo_borra_y_no_queda_inactivo(client):
    db = SessionLocal()
    ensure_usuarios_borrado_schema(db.get_bind())
    db.close()
    admin_id, admin_email, admin_clave = _crear_usuario("admin")
    target_id, target_email, _ = _crear_usuario("operator")
    token = _login(client, admin_email, admin_clave)

    db = SessionLocal()
    db.add(
        RegistroCambios(
            usuario_id=target_id,
            usuario_email=target_email,
            modulo="usuarios",
            tipo_cambio="CREAR",
            descripcion="alta de prueba",
        )
    )
    db.commit()
    db.close()

    r = client.delete(f"/api/v1/usuarios/{target_id}", headers=_bearer(token))
    assert r.status_code == 204, r.text

    listed = client.get(
        "/api/v1/usuarios",
        params={"page": 1, "page_size": 200, "is_active": True},
        headers=_bearer(token),
    )
    assert listed.status_code == 200, listed.text
    ids = [item["id"] for item in listed.json()["items"]]
    assert target_id not in ids

    missing = client.get(f"/api/v1/usuarios/{target_id}", headers=_bearer(token))
    assert missing.status_code == 404

    db = SessionLocal()
    assert db.query(User).filter(User.id == target_id).first() is None
    cambio = (
        db.query(RegistroCambios)
        .filter(RegistroCambios.usuario_email == target_email)
        .first()
    )
    assert cambio is not None
    assert cambio.usuario_id is None
    db.query(RegistroCambios).filter(RegistroCambios.usuario_email == target_email).delete()
    db.query(User).filter(User.id == admin_id).delete()
    db.commit()
    db.close()


def test_no_puede_eliminar_su_propia_cuenta(client):
    admin_id, admin_email, admin_clave = _crear_usuario("admin")
    token = _login(client, admin_email, admin_clave)
    r = client.delete(f"/api/v1/usuarios/{admin_id}", headers=_bearer(token))
    assert r.status_code == 400
    db = SessionLocal()
    assert db.query(User).filter(User.id == admin_id).first() is not None
    db.query(User).filter(User.id == admin_id).delete()
    db.commit()
    db.close()
