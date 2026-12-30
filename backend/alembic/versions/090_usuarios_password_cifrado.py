"""Copia cifrada de la clave vigente, consultable solo por itmaster.

Revision ID: 090_usuarios_password_cifrado
Revises: 089_auditoria_ocultar_secretos
"""
from alembic import op
import sqlalchemy as sa

revision = "090_usuarios_password_cifrado"
down_revision = "089_auditoria_ocultar_secretos"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("usuarios", sa.Column("password_cifrado", sa.String(length=512), nullable=True))


def downgrade() -> None:
    op.drop_column("usuarios", "password_cifrado")
