/**
 * Alineado con backend MONTO_UMBRAL_REVISION_MANUAL:
 * cifra >= 600 (Bs o USD, sin convertir) → revisión manual.
 * Binance: cifra > 400 en cualquier moneda → revisión manual.
 */
export const MONTO_UMBRAL_REVISION_MANUAL = 600
export const MONTO_UMBRAL_REVISION_MANUAL_BINANCE = 400

export function esInstitucionBinance(institucion?: string | null): boolean {
  return (institucion || '').toLowerCase().includes('binance')
}

export function montoRequiereRevisionManual(
  monto: number | null | undefined,
  institucion?: string | null
): boolean {
  if (monto == null || !Number.isFinite(monto)) return false
  if (esInstitucionBinance(institucion)) {
    return monto > MONTO_UMBRAL_REVISION_MANUAL_BINANCE
  }
  return monto >= MONTO_UMBRAL_REVISION_MANUAL
}

export function mensajeMontoRevisionManual(
  monto: number,
  institucion?: string | null
): string {
  const cifra = monto.toLocaleString('es-VE', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })
  const umbral = esInstitucionBinance(institucion)
    ? `superior a ${MONTO_UMBRAL_REVISION_MANUAL_BINANCE.toLocaleString('es-VE')}`
    : `igual o superior a ${MONTO_UMBRAL_REVISION_MANUAL.toLocaleString('es-VE')}`
  return (
    `El monto (${cifra}) es ${umbral}; ` +
    'requiere revisión manual antes de autoconciliar.'
  )
}
