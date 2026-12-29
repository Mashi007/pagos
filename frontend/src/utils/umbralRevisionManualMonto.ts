/**
 * Alineado con backend MONTO_UMBRAL_REVISION_MANUAL:
 * cifra > 400 en cualquier banco (Bs o USD, sin convertir) → revisión manual.
 */
export const MONTO_UMBRAL_REVISION_MANUAL = 400

export function esInstitucionBinance(institucion?: string | null): boolean {
  return (institucion || '').toLowerCase().includes('binance')
}

export function montoRequiereRevisionManual(
  monto: number | null | undefined
): boolean {
  if (monto == null || !Number.isFinite(monto)) return false
  return monto > MONTO_UMBRAL_REVISION_MANUAL
}

export function mensajeMontoRevisionManual(monto: number): string {
  return (
    `El monto (${monto.toLocaleString('es-VE', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}) ` +
    `es superior a ${MONTO_UMBRAL_REVISION_MANUAL.toLocaleString('es-VE')}; ` +
    'requiere revisión manual antes de autoconciliar.'
  )
}
