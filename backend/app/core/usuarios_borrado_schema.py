"""Permite borrar un usuario sin romper bitacoras que lo referencian."""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.models.configuracion import Configuracion

logger = logging.getLogger(__name__)

_REFERENCIAS = (
    ("registro_cambios", "usuario_id"),
    ("auditoria_cartera_revision", "usuario_id"),
    ("auditoria_pago_control5_visto", "usuario_id"),
)


def _tabla_existe(conn, table: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = :table
            """
        ),
        {"table": table},
    ).fetchone()
    return row is not None


def _fk_actual(conn, table: str, column: str):
    return conn.execute(
        text(
            """
            SELECT tc.constraint_name, rc.delete_rule, c.is_nullable
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            JOIN information_schema.referential_constraints rc
              ON tc.constraint_name = rc.constraint_name
             AND tc.table_schema = rc.constraint_schema
            JOIN information_schema.constraint_column_usage ccu
              ON rc.unique_constraint_name = ccu.constraint_name
             AND rc.unique_constraint_schema = ccu.constraint_schema
            JOIN information_schema.columns c
              ON c.table_schema = tc.table_schema
             AND c.table_name = tc.table_name
             AND c.column_name = kcu.column_name
            WHERE tc.constraint_type = 'FOREIGN KEY'
              AND tc.table_schema = 'public'
              AND tc.table_name = :table
              AND kcu.column_name = :column
              AND ccu.table_name = 'usuarios'
            """
        ),
        {"table": table, "column": column},
    ).fetchone()


def ensure_usuarios_borrado_schema(engine: Engine) -> None:
    """Deja usuario_id nullable y con ON DELETE SET NULL en las bitacoras."""
    with engine.connect() as conn:
        for table, column in _REFERENCIAS:
            if not _tabla_existe(conn, table):
                continue
            fk = _fk_actual(conn, table, column)
            if fk is None:
                conn.execute(
                    text(f"ALTER TABLE {table} ALTER COLUMN {column} DROP NOT NULL")
                )
                continue
            constraint_name, delete_rule, is_nullable = fk
            if is_nullable != "YES":
                conn.execute(
                    text(f"ALTER TABLE {table} ALTER COLUMN {column} DROP NOT NULL")
                )
            if str(delete_rule).upper() != "SET NULL":
                conn.execute(
                    text(f"ALTER TABLE {table} DROP CONSTRAINT {constraint_name}")
                )
                conn.execute(
                    text(
                        f"""
                        ALTER TABLE {table}
                        ADD CONSTRAINT {constraint_name}
                        FOREIGN KEY ({column}) REFERENCES usuarios(id)
                        ON DELETE SET NULL
                        """
                    )
                )
        conn.commit()
        logger.info("[Usuarios] Referencias de borrado verificadas.")


def liberar_referencias_usuario(db: Session, user_id: int) -> None:
    """Suelta bitacoras y limpia sesion/codigo del usuario antes de borrarlo."""
    for table, column in _REFERENCIAS:
        existe = db.execute(
            text(
                """
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = :table
                """
            ),
            {"table": table},
        ).fetchone()
        if not existe:
            continue
        db.execute(
            text(f"UPDATE {table} SET {column} = NULL WHERE {column} = :user_id"),
            {"user_id": user_id},
        )
    claves = (f"auth_sesion:u{user_id}", f"auth_codigo:u{user_id}")
    db.query(Configuracion).filter(Configuracion.clave.in_(claves)).delete(
        synchronize_session=False
    )
