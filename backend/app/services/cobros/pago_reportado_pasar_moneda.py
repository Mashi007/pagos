"""
Montos al pasar un pago reportado de Cobros a cartera.

Si el reporte esta en bolivares, el pago de cartera queda registrado en BS
(moneda_registro y monto_bs_original). Las cuotas estan en USD, asi que
monto_pagado guarda el equivalente en dolares solo para la aplicacion.
El monto y la moneda del reporte no se modifican.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Optional

from sqlalchemy.orm import Session

from app.services.cobros.cedula_reportar_bs_service import (
    cedula_autorizada_para_bs,
    fuente_tasa_bs_efectiva_para_cedula,
)
from app.services.tasa_cambio_service import (
    convertir_bs_a_usd,
    obtener_tasa_por_fecha,
    valor_tasa_para_fuente,
)


class ErrorPasarReportadoMoneda(Exception):
    def __init__(self, mensaje: str):
        super().__init__(mensaje)
        self.mensaje = mensaje


@dataclass(frozen=True)
class MontosPagoDesdeReportado:
    moneda_registro: str
    monto_pagado_usd: float
    monto_bs_original: Optional[float]
    tasa_cambio_bs_usd: Optional[float]
    fecha_tasa_referencia: Optional[date]


def resolver_montos_al_pasar_reportado(
    db: Session,
    pr: object,
    *,
    cedula_raw: str,
    contexto: str = "aprobar",
) -> MontosPagoDesdeReportado:
    """
    Lee monto/moneda del reporte y devuelve los montos del pago de cartera.

    No escribe en el reporte. Un reporte en BS conserva esos bolivares.
    """
    moneda_pr = ((getattr(pr, "moneda", None) or "BS") or "").strip().upper()
    if moneda_pr == "USDT":
        moneda_pr = "USD"
    monto_reporte = float(getattr(pr, "monto", 0) or 0)
    fecha_pago = getattr(pr, "fecha_pago", None)
    importar = contexto == "importar"

    if moneda_pr == "USD":
        return MontosPagoDesdeReportado(
            moneda_registro="USD",
            monto_pagado_usd=monto_reporte,
            monto_bs_original=None,
            tasa_cambio_bs_usd=None,
            fecha_tasa_referencia=None,
        )

    if moneda_pr != "BS":
        if importar:
            raise ErrorPasarReportadoMoneda(
                f"Moneda no soportada en importacion: {moneda_pr}"
            )
        raise ErrorPasarReportadoMoneda(
            f"Moneda no soportada al importar desde cobros: {moneda_pr}"
        )

    if not cedula_autorizada_para_bs(db, cedula_raw):
        raise ErrorPasarReportadoMoneda(
            "Cedula no autorizada para pagos en bolivares"
            if importar
            else "Cédula no autorizada para pagos en bolívares."
        )

    if not fecha_pago:
        raise ErrorPasarReportadoMoneda(
            "Fecha de pago requerida para convertir bolivares a USD"
            if importar
            else "Fecha de pago requerida para convertir bolivares a USD al aplicar a cuotas."
        )

    tasa_obj = obtener_tasa_por_fecha(db, fecha_pago)
    if tasa_obj is None:
        if importar:
            raise ErrorPasarReportadoMoneda(
                "No hay tasa de cambio registrada para la fecha de pago "
                f"{fecha_pago.isoformat()}; no se puede importar en bolivares"
            )
        raise ErrorPasarReportadoMoneda(
            "No hay tasa de cambio oficial registrada para la fecha de pago "
            f"{fecha_pago.isoformat()}. Registre la tasa antes de aprobar pagos en bolívares."
        )

    fuente = fuente_tasa_bs_efectiva_para_cedula(
        db,
        (cedula_raw or "").replace("-", "").replace(" ", ""),
        fuente_almacenada=getattr(pr, "fuente_tasa_cambio", None),
    )
    if not fuente:
        raise ErrorPasarReportadoMoneda(
            "No hay tasa de cambio configurada para esta cédula en bolívares"
            if importar
            else (
                "No hay tasa de cambio configurada para esta cédula en bolívares. "
                "Verifique Pago Bs. antes de aprobar."
            )
        )

    tasa_res = valor_tasa_para_fuente(tasa_obj, fuente)
    if tasa_res is None or float(tasa_res) <= 0:
        if importar:
            raise ErrorPasarReportadoMoneda(
                f"No hay tasa {fuente.upper()} para la fecha de pago {fecha_pago.isoformat()}; "
                "no se puede importar en bolívares"
            )
        raise ErrorPasarReportadoMoneda(
            f"No hay tasa {fuente.upper()} registrada para la fecha de pago "
            f"{fecha_pago.isoformat()}. Registre la tasa en Tasas de cambio antes de aprobar."
        )

    tasa_aplicada = float(tasa_res)
    try:
        monto_usd = convertir_bs_a_usd(monto_reporte, tasa_aplicada)
    except ValueError as e:
        raise ErrorPasarReportadoMoneda(str(e)) from e

    return MontosPagoDesdeReportado(
        moneda_registro="BS",
        monto_pagado_usd=monto_usd,
        monto_bs_original=monto_reporte,
        tasa_cambio_bs_usd=tasa_aplicada,
        fecha_tasa_referencia=fecha_pago,
    )
