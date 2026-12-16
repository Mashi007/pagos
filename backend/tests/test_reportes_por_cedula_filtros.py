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
                "email": "a@x.com",
                "telefono": "04141234567",
                "modelo_moto": "DT 175",
                "total_financiamiento": 100,
                "total_abono": 40,
                "cuotas_totales": 2,
                "cuotas_pagadas": 0,
                "cuotas_atrasadas": 1,
                "monto_cuotas_atrasadas": 10,
                "fecha_aprobacion": "2025-01-10",
                "fecha_culminacion": "VIGENTE",
            },
            {
                "id_prestamo": 2,
                "cedula": "V2",
                "nombre": "B",
                "email": "",
                "telefono": "",
                "modelo_moto": "",
                "total_financiamiento": 200,
                "total_abono": 200,
                "cuotas_totales": 2,
                "cuotas_pagadas": 2,
                "cuotas_atrasadas": 0,
                "monto_cuotas_atrasadas": 0,
                "fecha_aprobacion": "2025-02-01",
                "fecha_culminacion": "2026-11-01",
            },
        ],
        "2026-11-15 02:50:00",
    )
    ws = openpyxl.load_workbook(io.BytesIO(contenido)).active
    assert "2026-11-15 02:50:00" in str(ws.cell(row=2, column=1).value)
    encabezados = [c.value for c in ws[5]]
    assert encabezados.index("Email") + 1 == encabezados.index("Teléfono")
    assert encabezados.index("Teléfono") + 1 == encabezados.index("Modelo de moto")
    assert "Saldo atrasado ($)" in encabezados
    assert "Fecha de aprobación" in encabezados
    assert "Inicio del crédito" not in encabezados
    assert "Fecha de culminación" in encabezados
    assert ws.cell(row=6, column=4).value == "a@x.com"
    assert ws.cell(row=6, column=5).value == "04141234567"
    assert ws.cell(row=6, column=6).value == "DT 175"
    assert ws.cell(row=6, column=13).value == "2025-01-10"
    assert ws.cell(row=6, column=14).value == "VIGENTE"
    assert ws.cell(row=7, column=13).value == "2025-02-01"
    assert ws.cell(row=7, column=14).value == "2026-11-01"


def test_fecha_pago_iso():
    from datetime import date, datetime

    from app.api.v1.endpoints.reportes.reportes_cedula import _fecha_pago_iso

    assert _fecha_pago_iso(None) == ""
    assert _fecha_pago_iso(date(2025, 3, 4)) == "2025-03-04"
    assert _fecha_pago_iso(datetime(2025, 3, 4, 15, 30)) == "2025-03-04"


def test_docstring_usa_fecha_aprobacion_y_vigente():
    """Fecha de aprobación del préstamo; culminación = última cuota pagada o VIGENTE."""
    import inspect

    from app.api.v1.endpoints.reportes import reportes_cedula as mod

    doc = inspect.getdoc(mod.get_reportes_por_cedula) or ""
    assert "fecha_aprobacion" in doc.lower() or "fecha de aprobación" in doc.lower()
    assert "última cuota" in doc.lower() or "ultima cuota" in doc.lower()
    assert "VIGENTE" in doc
    assert "telefono" in doc.lower() or "teléfono" in doc.lower()
    assert "modelo" in doc.lower()
    src = inspect.getsource(mod.get_reportes_por_cedula)
    assert "fecha_aprobacion" in src
    assert "Cliente.telefono" in src
    assert "modelo_vehiculo" in src
    assert "modelo_vehiculo_id" in src
    assert "ModeloVehiculo" in src
    assert "inicio_amort_map" not in src
    assert "primer_pago_map" not in src
    assert "ultimo_pago_map" not in src
    assert "func.max(Cuota.numero_cuota)" in src


def test_fecha_culminacion_o_vigente():
    from datetime import date

    from app.api.v1.endpoints.reportes.reportes_cedula import (
        _fecha_culminacion_o_vigente,
    )

    assert _fecha_culminacion_o_vigente(None) == "VIGENTE"
    assert _fecha_culminacion_o_vigente(date(2026, 5, 28)) == "2026-05-28"
