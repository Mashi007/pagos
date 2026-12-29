"""
Endpoints de health check para monitoreo y debugging de la aplicación.
Solo GET /health/ es público; el resto exige sesión de administrador.

GET /health/                        - Health check básico
GET /health/db                      - Verifica conexión a BD y tablas críticas
GET /health/cobros                  - Módulo Cobros: BD, GEMINI_API_KEY y SMTP configurados (sin exponer secretos)
GET /health/gemini-live             - Prueba real a la API Gemini (facturacion / permisos; sin exponer la clave)
GET /health/clientes-stats-diagnostico - Diagnóstico KPI nuevos_este_mes
GET /health/detailed                - Reporte completo
GET /health/integrity               - Integridad préstamos/cuotas/pagos (cédula en clientes, cuotas con prestamo_id, pagos con prestamo_id, préstamos sin cuotas)
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text, inspect
from app.core.database import get_db, engine, BUSINESS_TIMEZONE
from app.core.deps import require_admin
import logging
import time

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/health", tags=["health"])


_PROBE_TTL_SEC = 300
_probe_cache: dict = {}


def _cached_probe(key: str, fn):
    """Reutiliza el resultado de una prueba real a Gemini para no consumir créditos en cada llamada."""
    hit = _probe_cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _PROBE_TTL_SEC:
        return hit[1]
    result = fn()
    _probe_cache[key] = (now, result)
    return result


@router.get("/")
async def health_check():
    """Health check básico: confirma que la API está up."""
    return {
        "status": "ok",
        "message": "API is running",
    }


@router.get("/db", dependencies=[Depends(require_admin)])
async def health_check_db(db: Session = Depends(get_db)):
    """Verifica BD: conexión, tablas críticas, acceso.
    
    Retorna:
        - status: "ok" si todo está bien, "error" si hay problemas
        - db_connected: booleano indicando si hay conexión
        - tables_exist: dict con presencia de tablas críticas
        - prestamos_count: cantidad de registros en tabla 'prestamos'
        - error: mensaje de error si aplica
    """
    result = {
        "status": "ok",
        "db_connected": False,
        "tables_exist": {},
        "prestamos_count": 0,
        "error": None,
    }
    
    try:
        # Verificar conexión básica
        db.execute(text("SELECT 1"))
        result["db_connected"] = True
        logger.debug("[Health] Conexión a BD verificada")
        
        # Verificar tablas críticas (incluye módulos Cobros, auth, reportes)
        CRITICAL_TABLES = [
            "clientes",
            "prestamos",
            "cuotas",
            "pagos",
            "pagos_con_errores",
            "revisar_pagos",
            "cuota_pagos",
            "pagos_whatsapp",
            "tickets",
            "pagos_reportados",
            "usuarios",
        ]
        
        inspector = inspect(engine)
        existing_tables = inspector.get_table_names()
        
        for table in CRITICAL_TABLES:
            result["tables_exist"][table] = table in existing_tables
        
        # Contar registros en tabla crítica
        prestamos_count_result = db.execute(
            text("SELECT COUNT(*) FROM prestamos")
        ).scalar()
        result["prestamos_count"] = prestamos_count_result or 0
        
        # Determinar status
        all_tables_exist = all(result["tables_exist"].values())
        if not all_tables_exist:
            result["status"] = "error"
            missing = [t for t, exists in result["tables_exist"].items() if not exists]
            result["error"] = f"Tablas faltantes: {missing}"
        
        return result
        
    except Exception as e:
        result["status"] = "error"
        result["error"] = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[Health] Error en health_check_db: {result['error']}")
        raise HTTPException(status_code=503, detail=result)


@router.get("/gemini", dependencies=[Depends(require_admin)])
async def health_check_gemini():
    """Test indirecto de Gemini: prompt de texto simple para verificar API key y que el servicio responde."""
    from app.services.pagos_gmail.gemini_service import check_gemini_available
    result = _cached_probe("gemini", check_gemini_available)
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail=result)
    return result


@router.get("/clientes-stats-diagnostico", dependencies=[Depends(require_admin)])
async def health_clientes_stats_diagnostico(db: Session = Depends(get_db)):
    """
    Diagnóstico del KPI nuevos_este_mes.
    Para auditar por qué el KPI puede estar en 0.
    """
    try:
        mes_bd = db.execute(
            text(
                f"SELECT date_trunc('month', (CURRENT_TIMESTAMP AT TIME ZONE '{BUSINESS_TIMEZONE}'))"
            )
        ).scalar()
        total_con_fecha = db.scalar(
            text("SELECT count(*)::int FROM clientes WHERE fecha_registro IS NOT NULL")
        ) or 0
        nuevos = db.scalar(
            text(f"""
            SELECT count(*)::int FROM clientes
            WHERE fecha_registro IS NOT NULL
              AND date_trunc('month', fecha_registro)
                  = date_trunc('month', (CURRENT_TIMESTAMP AT TIME ZONE '{BUSINESS_TIMEZONE}'))
        """)
        ) or 0
        ejemplo = db.execute(text("""
            SELECT id, fecha_registro::text
            FROM clientes
            WHERE fecha_registro IS NOT NULL
            ORDER BY fecha_registro DESC
            LIMIT 1
        """)).first()
        return {
            "mes_actual_bd": str(mes_bd) if mes_bd else None,
            "total_con_fecha_registro": int(total_con_fecha),
            "nuevos_este_mes": int(nuevos),
            "ejemplo_ultimo_registro": {"id": ejemplo[0], "fecha_registro": ejemplo[1]} if ejemplo else None,
        }
    except Exception as e:
        logger.exception("Error en health/clientes-stats-diagnostico: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/cobros", dependencies=[Depends(require_admin)])
async def health_check_cobros(db: Session = Depends(get_db)):
    """
    Verifica que el módulo Cobros tenga lo necesario para operar:
    - BD accesible
    - GEMINI_API_KEY configurado (sin llamar a la API, sin exponer el valor)
    - Servicio Gemini de Cobros = servicio del sistema (app.services.pagos_gmail.gemini_service)
    - SMTP con credenciales no vacías (desde Configuración > Email o .env)

    No expone secretos. Útil para despliegue y alertas (ej. Uptime Robot).
    """
    from app.core.config import settings
    from app.core.email_config_holder import get_smtp_config

    result = {
        "status": "ok",
        "db_ok": False,
        "gemini_configured": False,
        "cobros_gemini_service_connected": False,
        "smtp_configured": False,
        "error": None,
    }

    # Fase 1: BD
    try:
        db.execute(text("SELECT 1"))
        result["db_ok"] = True
        logger.info("[Health/cobros] Fase BD: OK")
    except Exception as e:
        result["status"] = "error"
        result["error"] = f"BD: {type(e).__name__}: {str(e)[:200]}"
        logger.warning("[Health/cobros] Fase BD: ERROR - %s", e)
        return result

    # Fase 2: Gemini configurado (GEMINI_API_KEY)
    gemini_key = getattr(settings, "GEMINI_API_KEY", None) or ""
    result["gemini_configured"] = bool((gemini_key or "").strip())
    if result["gemini_configured"]:
        logger.info("[Health/cobros] Fase Gemini configurado: OK")
    else:
        logger.warning("[Health/cobros] Fase Gemini configurado: NO (GEMINI_API_KEY vacío o no configurado)")

    # Fase 3: Servicio Gemini para Cobros (compare_form_with_image cargable)
    try:
        from app.services.pagos_gmail.gemini_service import compare_form_with_image
        result["cobros_gemini_service_connected"] = callable(compare_form_with_image)
        if result["cobros_gemini_service_connected"]:
            logger.info("[Health/cobros] Fase Gemini servicio Cobros: OK")
        else:
            logger.warning("[Health/cobros] Fase Gemini servicio Cobros: NO (compare_form_with_image no callable)")
    except Exception as e:
        logger.warning("[Health/cobros] Fase Gemini servicio Cobros: ERROR - %s", e)

    # Fase 4: SMTP (host, usuario, contraseña)
    cfg = get_smtp_config()
    has_host = bool((cfg.get("smtp_host") or "").strip())
    has_user = bool((cfg.get("smtp_user") or "").strip())
    has_pass = bool((cfg.get("smtp_password") or "").strip())
    result["smtp_configured"] = has_host and has_user and has_pass
    if result["smtp_configured"]:
        logger.info("[Health/cobros] Fase SMTP: OK")
    else:
        missing = []
        if not has_host:
            missing.append("host")
        if not has_user:
            missing.append("usuario")
        if not has_pass:
            missing.append("contraseña")
        logger.warning("[Health/cobros] Fase SMTP: NO - faltan: %s", ", ".join(missing))

    if not result["gemini_configured"] or not result["smtp_configured"] or not result["cobros_gemini_service_connected"]:
        result["status"] = "degraded"
        parts = []
        if not result["gemini_configured"]:
            parts.append("GEMINI_API_KEY no configurado")
        if result["gemini_configured"] and not result["cobros_gemini_service_connected"]:
            parts.append("Servicio Gemini para Cobros no cargable")
        if not result["smtp_configured"]:
            parts.append("SMTP incompleto (host/usuario/contraseña)")
        result["error"] = "; ".join(parts) if parts else result.get("error")
        logger.warning("[Health/cobros] Resultado: degraded - %s", result["error"])
    else:
        logger.info("[Health/cobros] Resultado: ok (todas las fases OK)")

    return result


@router.get("/gemini-live", dependencies=[Depends(require_admin)])
async def health_gemini_live():
    """
    Llama a Gemini con un prompt minimo. Sirve para saber si Google ya desbloqueo la cuenta
    tras pagar facturacion (el /health/cobros solo comprueba que exista GEMINI_API_KEY).
    """
    from app.services.pagos_gmail.gemini_probe import probe_gemini_live

    probe = _cached_probe("gemini-live", probe_gemini_live)
    status = "ok" if probe.get("ok") else "error"
    return {"status": status, **probe}


@router.get("/integrity", dependencies=[Depends(require_admin)])
async def health_integrity_prestamos(db: Session = Depends(get_db)):
    """
    Verifica integridad referencial y reglas de negocio analizadas por SQL:
    - Préstamos: todos con cliente existente y con cédula
    - Cuotas: todas con prestamo_id válido (no huérfanas)
    - Pagos: los que tienen prestamo_id apuntan a un préstamo existente
    - Préstamos APROBADO sin cuotas (informativo; pueden generarse desde Revisión Manual / asignar fecha)
    Útil para monitoreo (cron, Uptime Robot) o revisión manual.
    """
    result = {
        "status": "ok",
        "total_prestamos": 0,
        "prestamos_sin_cliente_o_sin_cedula": 0,
        "cuotas_sin_prestamo_id": 0,
        "cuotas_con_prestamo_id_invalido": 0,
        "pagos_con_prestamo_id": 0,
        "pagos_con_prestamo_id_invalido": 0,
        "prestamos_sin_cuotas": 0,
        "prestamos_aprobado_sin_cuotas": 0,
        # Trazabilidad (informativo; no altera el status base para no romper monitoreo actual)
        "pagos_con_prestamo_y_monto_sin_cuota_pagos": 0,
        "pagos_con_prestamo_y_monto_con_cuota_pagos": 0,
        "cuotas_con_total_pagado_sin_cuota_pagos": 0,
        "error": None,
    }
    try:
        # Total préstamos
        r = db.execute(text("SELECT COUNT(*) FROM prestamos"))
        result["total_prestamos"] = r.scalar() or 0

        # Préstamos sin cliente o con cliente sin cédula
        r = db.execute(text("""
            SELECT COUNT(*) FROM prestamos p
            LEFT JOIN clientes c ON c.id = p.cliente_id
            WHERE c.id IS NULL OR TRIM(COALESCE(c.cedula, '')) = ''
        """))
        result["prestamos_sin_cliente_o_sin_cedula"] = r.scalar() or 0

        # Cuotas sin prestamo_id
        r = db.execute(text("SELECT COUNT(*) FROM cuotas WHERE prestamo_id IS NULL"))
        result["cuotas_sin_prestamo_id"] = r.scalar() or 0

        # Cuotas con prestamo_id que no existe
        r = db.execute(text("""
            SELECT COUNT(*) FROM cuotas c
            LEFT JOIN prestamos p ON p.id = c.prestamo_id
            WHERE p.id IS NULL
        """))
        result["cuotas_con_prestamo_id_invalido"] = r.scalar() or 0

        # Pagos con prestamo_id (informativo)
        r = db.execute(text("SELECT COUNT(*) FROM pagos WHERE prestamo_id IS NOT NULL"))
        result["pagos_con_prestamo_id"] = r.scalar() or 0

        # Pagos con prestamo_id que no existe
        r = db.execute(text("""
            SELECT COUNT(*) FROM pagos pg
            LEFT JOIN prestamos p ON p.id = pg.prestamo_id
            WHERE pg.prestamo_id IS NOT NULL AND p.id IS NULL
        """))
        result["pagos_con_prestamo_id_invalido"] = r.scalar() or 0

        # Préstamos sin ninguna cuota
        r = db.execute(text("""
            SELECT COUNT(*) FROM prestamos p
            WHERE NOT EXISTS (SELECT 1 FROM cuotas c WHERE c.prestamo_id = p.id)
        """))
        result["prestamos_sin_cuotas"] = r.scalar() or 0

        # Préstamos APROBADO sin cuotas (candidatos a generar cuotas)
        r = db.execute(text("""
            SELECT COUNT(*) FROM prestamos p
            WHERE p.estado = 'APROBADO'
              AND NOT EXISTS (SELECT 1 FROM cuotas c WHERE c.prestamo_id = p.id)
        """))
        result["prestamos_aprobado_sin_cuotas"] = r.scalar() or 0

        # Trazabilidad: pagos y cuotas con montos aplicados pero sin filas en cuota_pagos
        # - Pagos: prestamo_id existe + monto_pagado > 0 y NO existe cuota_pagos para ese pago.
        r = db.execute(text("""
            SELECT COUNT(*)
            FROM pagos p
            WHERE p.prestamo_id IS NOT NULL
              AND p.monto_pagado > 0
              AND NOT EXISTS (
                SELECT 1 FROM cuota_pagos cp WHERE cp.pago_id = p.id
              )
        """))
        result["pagos_con_prestamo_y_monto_sin_cuota_pagos"] = r.scalar() or 0

        # - Pagos con trazabilidad: existen en cuota_pagos.
        r = db.execute(text("""
            SELECT COUNT(*)
            FROM pagos p
            WHERE p.prestamo_id IS NOT NULL
              AND p.monto_pagado > 0
              AND EXISTS (
                SELECT 1 FROM cuota_pagos cp WHERE cp.pago_id = p.id
              )
        """))
        result["pagos_con_prestamo_y_monto_con_cuota_pagos"] = r.scalar() or 0

        # - Cuotas: total_pagado > 0 y pago_id existe, pero NO hay cuota_pagos para esa cuota.
        r = db.execute(text("""
            SELECT COUNT(*)
            FROM cuotas c
            WHERE c.total_pagado IS NOT NULL
              AND c.total_pagado > 0
              AND c.pago_id IS NOT NULL
              AND NOT EXISTS (
                SELECT 1 FROM cuota_pagos cp WHERE cp.cuota_id = c.id
              )
        """))
        result["cuotas_con_total_pagado_sin_cuota_pagos"] = r.scalar() or 0

        # Status: error si hay integridad rota
        if (
            result["prestamos_sin_cliente_o_sin_cedula"] > 0
            or result["cuotas_sin_prestamo_id"] > 0
            or result["cuotas_con_prestamo_id_invalido"] > 0
            or result["pagos_con_prestamo_id_invalido"] > 0
        ):
            result["status"] = "error"
            result["error"] = (
                "Integridad rota: préstamos sin cliente/cédula, cuotas huérfanas o pagos con prestamo_id inválido."
            )
        elif result["prestamos_aprobado_sin_cuotas"] > 0:
            result["status"] = "degraded"
            result["error"] = (
                f"{result['prestamos_aprobado_sin_cuotas']} préstamo(s) APROBADO sin cuotas. "
                "Pueden generarse desde Revisión Manual o Asignar fecha."
            )

        return result
    except Exception as e:
        result["status"] = "error"
        result["error"] = f"{type(e).__name__}: {str(e)}"
        logger.exception("Error en health/integrity: %s", e)
        raise HTTPException(status_code=503, detail=result)


@router.get("/detailed", dependencies=[Depends(require_admin)])
async def health_check_detailed(db: Session = Depends(get_db)):
    """Reporte detallado (para desarrollo y debugging).
    
    Incluye:
        - Tablas existentes en BD
        - Counts de tablas principales
        - Pool de conexiones
        - Información de configuración (sin secretos)
    
    """
    try:
        from app.core.config import settings
        
        # Obtener tablas
        inspector = inspect(engine)
        tables = inspector.get_table_names()
        
        # Counts principales (incluye tablas Cobros y usuarios)
        counts = {}
        table_counts = [
            "clientes", "prestamos", "cuotas", "pagos", "pagos_con_errores",
            "pagos_whatsapp", "tickets", "pagos_reportados", "usuarios",
        ]
        for table in table_counts:
            if table in tables:
                try:
                    count = db.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0
                    counts[table] = count
                except Exception as e:
                    counts[table] = f"Error: {str(e)[:50]}"
        
        # Pool stats
        pool_status = {
            "pool_size": engine.pool.size(),
            "checked_out_count": engine.pool.checkedout(),
        }
        
        # No exponer database_url en producción (evita filtrar parte de la cadena de conexión)
        show_db_url = getattr(settings, "DEBUG", False) is True
        return {
            "status": "ok",
            "tables": tables,
            "table_counts": counts,
            "pool": pool_status,
            "database_url": (settings.DATABASE_URL[:80] if settings.DATABASE_URL else None) if show_db_url else "[oculto en producción]",
            "environment": getattr(settings, "ENVIRONMENT", None),
        }
        
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"Error en health_check_detailed: {str(e)}"
        )
