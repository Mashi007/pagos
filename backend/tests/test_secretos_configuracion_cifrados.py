# -*- coding: utf-8 -*-
"""Las credenciales de OpenRouter, Informe de pagos y Gmail cobranza se guardan cifradas."""
import json
import uuid

import pytest

from app.api.v1.endpoints.configuracion_ai import routes as ai_routes
from app.api.v1.endpoints.configuracion_informe_pagos import routes as informe_routes
from app.core import informe_pagos_config_holder as holder
from app.core.database import SessionLocal
from app.core.secret_fields import CONFIG_SECRET_FIELDS, encrypt_existing_config_secrets, is_encrypted
from app.models.configuracion import Configuracion
from app.services import ai_imagen_respuesta
from app.services.pagos_gmail import credentials as creds


@pytest.fixture
def db():
    session = SessionLocal()
    previo = {}
    for clave in CONFIG_SECRET_FIELDS:
        row = session.get(Configuracion, clave)
        previo[clave] = row.valor if row else None
        if row:
            session.delete(row)
    session.commit()
    yield session
    session.rollback()
    for clave, valor in previo.items():
        row = session.get(Configuracion, clave)
        if row:
            session.delete(row)
            session.flush()
        if valor is not None:
            session.add(Configuracion(clave=clave, valor=valor))
    session.commit()
    session.close()
    holder._current.clear()
    holder.invalidate_informe_pagos_config_cache()


def _valor():
    return f"ficticio-{uuid.uuid4().hex}"


def _raw(db, clave):
    db.expire_all()
    return json.loads(db.get(Configuracion, clave).valor)


def test_openrouter_cifrado(db):
    clave = _valor()
    ai_routes.put_ai_configuracion(ai_routes.AIConfigUpdate(openrouter_api_key=clave), db=db, _admin=None)
    assert is_encrypted(_raw(db, "configuracion_ai")["openrouter_api_key"])
    ai_routes._set_prompt_personalizado(db, "hola")
    assert is_encrypted(_raw(db, "configuracion_ai")["openrouter_api_key"])
    ai_routes._ai_config_stub["openrouter_api_key"] = None
    ai_routes._load_ai_config_from_db(db)
    assert ai_routes._ai_config_stub["openrouter_api_key"] == clave
    assert ai_imagen_respuesta._load_ai_config(db)["api_key"] == clave


def test_informe_pagos_cifrado(db):
    secreto, credenciales = _valor(), json.dumps({"private_key": _valor()})
    informe_routes.put_informe_pagos_configuracion(
        informe_routes.InformePagosConfigUpdate(
            google_oauth_client_id="cliente", google_oauth_client_secret=secreto, google_credentials_json=credenciales
        ),
        db=db,
    )
    informe_routes.put_informe_pagos_configuracion(
        informe_routes.InformePagosConfigUpdate(google_oauth_client_secret="***"), db=db
    )
    raw = _raw(db, "informe_pagos_config")
    assert raw["google_oauth_client_id"] == "cliente"
    assert is_encrypted(raw["google_oauth_client_secret"]) and is_encrypted(raw["google_credentials_json"])
    holder.sync_from_db(force=True)
    assert holder.get_google_oauth_client_secret() == secreto
    assert holder.get_google_credentials_json() == credenciales


def test_migra_valores_en_claro(db):
    token = _valor()
    db.add(Configuracion(clave=creds.CLAVE_COBRANZA_GMAIL_TOKENS, valor=json.dumps({"refresh_token": token})))
    db.add(Configuracion(clave="informe_pagos_config", valor=json.dumps({"google_oauth_refresh_token": token})))
    db.commit()
    assert creds._load_cobranza_tokens_from_db(db)["refresh_token"] == token
    assert encrypt_existing_config_secrets(db) == 2
    assert encrypt_existing_config_secrets(db) == 0
    assert is_encrypted(_raw(db, creds.CLAVE_COBRANZA_GMAIL_TOKENS)["refresh_token"])
    assert creds._load_cobranza_tokens_from_db(db)["refresh_token"] == token
    holder.sync_from_db(force=True)
    assert holder.get_google_oauth_refresh_token() == token


def test_archivo_cobranza_cifrado(db, tmp_path, monkeypatch):
    ruta = tmp_path / "tokens.json"
    monkeypatch.setattr(creds, "_cobranza_tokens_path_resolved", lambda: str(ruta))
    token = _valor()
    creds.save_cobranza_gmail_tokens(refresh_token=token, db=db)
    assert token not in ruta.read_text()
    payload, origen = creds.load_cobranza_gmail_token_payload()
    assert origen == "file" and payload["refresh_token"] == token
