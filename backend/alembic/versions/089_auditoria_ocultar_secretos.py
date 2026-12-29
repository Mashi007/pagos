"""Oculta claves y credenciales que quedaron guardadas en auditoria.detalles.

Revision ID: 089_auditoria_ocultar_secretos
Revises: 088_cobranzas_pagos_confirmados_manual
"""
import re

from alembic import op
import sqlalchemy as sa

revision = "089_auditoria_ocultar_secretos"
down_revision = "088_cobranzas_pagos_confirmados_manual"
branch_labels = None
depends_on = None

_FRAGMENTS = (
    "password",
    "passwd",
    "contrasena",
    "contraseña",
    "secret",
    "api_key",
    "apikey",
    "api-key",
    "private_key",
    "privatekey",
    "credential",
    "credencial",
    "authorization",
    "token",
    "bearer",
)
_EXACT = {"otp", "codigo_otp"}
_ALLOWED = {"max_tokens", "tokens_usados", "token_type", "page_token"}
_KEY_RE = re.compile(r'"((?:[^"\\]|\\.)*)"\s*:\s*')
_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*(?:"|\\?$)', re.S)
_SCALAR_RE = re.compile(r"[^,}\]]*")


def _sensitive(key: str) -> bool:
    k = key.strip().lower()
    if k in _EXACT:
        return True
    return k not in _ALLOWED and any(f in k for f in _FRAGMENTS)


def _redact(text: str) -> str:
    out, pos = [], 0
    while (m := _KEY_RE.search(text, pos)) is not None:
        start = m.end()
        out.append(text[pos:start])
        if not _sensitive(m.group(1)):
            pos = start
            continue
        out.append('"[REDACTED]"')
        if start < len(text) and text[start] in "{[":
            return "".join(out)
        vm = _STRING_RE.match(text, start) or _SCALAR_RE.match(text, start)
        pos = vm.end()
    out.append(text[pos:])
    return "".join(out)


def upgrade() -> None:
    bind = op.get_bind()
    table = sa.table("auditoria", sa.column("id", sa.Integer), sa.column("detalles", sa.Text))
    cond = sa.or_(*[table.c.detalles.ilike(f"%{f}%") for f in (*_FRAGMENTS, "otp")])
    last_id = 0
    while True:
        rows = bind.execute(
            sa.select(table.c.id, table.c.detalles)
            .where(table.c.id > last_id, cond)
            .order_by(table.c.id)
            .limit(1000)
        ).all()
        if not rows:
            break
        for row_id, detalles in rows:
            last_id = row_id
            clean = _redact(detalles)
            if clean != detalles:
                bind.execute(table.update().where(table.c.id == row_id).values(detalles=clean))


def downgrade() -> None:
    pass
