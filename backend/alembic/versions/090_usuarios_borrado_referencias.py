"""Permite borrar usuarios sin romper bitacoras.

Revision ID: 090_usuarios_borrado_referencias
Revises: 089_auditoria_ocultar_secretos
"""
from alembic import op
from sqlalchemy import inspect

revision = "090_usuarios_borrado_referencias"
down_revision = "089_auditoria_ocultar_secretos"
branch_labels = None
depends_on = None

_REFERENCIAS = (
    ("registro_cambios", "usuario_id", "registro_cambios_usuario_id_fkey"),
    (
        "auditoria_cartera_revision",
        "usuario_id",
        "auditoria_cartera_revision_usuario_id_fkey",
    ),
    (
        "auditoria_pago_control5_visto",
        "usuario_id",
        "auditoria_pago_control5_visto_usuario_id_fkey",
    ),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tablas = set(inspector.get_table_names())
    for table, column, constraint in _REFERENCIAS:
        if table not in tablas:
            continue
        op.alter_column(table, column, nullable=True)
        inspector = inspect(bind)
        existentes = {
            fk["name"] for fk in inspector.get_foreign_keys(table) if fk.get("name")
        }
        if constraint in existentes:
            op.drop_constraint(constraint, table, type_="foreignkey")
        op.create_foreign_key(
            constraint,
            table,
            "usuarios",
            [column],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tablas = set(inspector.get_table_names())
    for table, column, constraint in _REFERENCIAS:
        if table not in tablas:
            continue
        existentes = {
            fk["name"] for fk in inspector.get_foreign_keys(table) if fk.get("name")
        }
        if constraint in existentes:
            op.drop_constraint(constraint, table, type_="foreignkey")
        op.create_foreign_key(
            constraint,
            table,
            "usuarios",
            [column],
            ["id"],
        )
