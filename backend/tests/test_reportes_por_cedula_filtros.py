"""Filtros del reporte Por cédula: abonos operativos (ANULADO*/DUPLICADO)."""

from __future__ import annotations

from app.api.v1.endpoints.reportes.reportes_cedula import _expr_pago_operativo


def test_expr_pago_operativo_excluye_anulado_y_duplicado():
    expr = _expr_pago_operativo()
    sql = str(expr.compile(compile_kwargs={"literal_binds": True})).upper()
    assert "ANULADO" in sql
    assert "DUPLICADO" in sql


def test_monto_atrasado_usa_saldo_pendiente():
    """Un abono parcial debe reducir el monto atrasado (monto − total_pagado)."""
    from app.api.v1.endpoints.reportes.reportes_cedula import _expr_saldo_cuota

    sql = str(_expr_saldo_cuota().compile()).lower()
    assert "greatest" in sql
    assert "total_pagado" in sql
    assert "monto" in sql


def test_excel_incluye_hora_de_generacion():
    import io

    import openpyxl

    from app.api.v1.endpoints.reportes.reportes_cedula import _generar_excel_por_cedula

    contenido = _generar_excel_por_cedula(
        [
            {
                "id_prestamo": 1,
                "cedula": "V1",
                "nombre": "A",
                "email": "",
                "total_financiamiento": 100,
                "total_abono": 40,
                "cuotas_totales": 2,
                "cuotas_pagadas": 0,
                "cuotas_atrasadas": 1,
                "monto_cuotas_atrasadas": 10,
                "inicio_credito": "2025-01-10",
                "fecha_culminacion": "2026-11-01",
            }
        ],
        "2026-11-15 02:50:00",
    )
    ws = openpyxl.load_workbook(io.BytesIO(contenido)).active
    assert "2026-11-15 02:50:00" in str(ws.cell(row=2, column=1).value)
    encabezados = [c.value for c in ws[5]]
    assert "Saldo atrasado ($)" in encabezados
    assert "Inicio del crédito" in encabezados
    assert "Fecha de culminación" in encabezados
    assert ws.cell(row=6, column=11).value == "2025-01-10"
    assert ws.cell(row=6, column=12).value == "2026-11-01"


def test_fecha_pago_iso():
    from datetime import date, datetime

    from app.api.v1.endpoints.reportes.reportes_cedula import _fecha_pago_iso

    assert _fecha_pago_iso(None) == ""
    assert _fecha_pago_iso(date(2025, 3, 4)) == "2025-03-04"
    assert _fecha_pago_iso(datetime(2025, 3, 4, 15, 30)) == "2025-03-04"


def test_fecha_culminacion_solo_si_credito_100_por_ciento():
    """Vigente (cuotas incompletas) → vacío; al 100% → fecha del último pago."""
    from datetime import date

    from app.api.v1.endpoints.reportes.reportes_cedula import (
        _fecha_culminacion_si_completo,
    )

    ultimo = date(2026, 11, 1)
    # Vigente: aún faltan cuotas → no aplica culminación
    assert _fecha_culminacion_si_completo(ultimo, cuotas_totales=12, cuotas_pagadas=5) == ""
    assert _fecha_culminacion_si_completo(ultimo, cuotas_totales=12, cuotas_pagadas=11) == ""
    assert _fecha_culminacion_si_completo(ultimo, cuotas_totales=0, cuotas_pagadas=0) == ""
    # 100% del crédito pagado → sí muestra fecha
    assert _fecha_culminacion_si_completo(ultimo, cuotas_totales=12, cuotas_pagadas=12) == "2026-11-01"
    assert _fecha_culminacion_si_completo(None, cuotas_totales=12, cuotas_pagadas=12) == ""
