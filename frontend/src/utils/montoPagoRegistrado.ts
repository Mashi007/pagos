import { formatMontoBsVe } from './montoLatam'

export type PagoMontoRegistrado = {
  monto_pagado?: number | string | null
  moneda_registro?: string | null
  monto_bs_original?: number | string | null
}

function monedaNormalizada(raw: string | null | undefined): string {
  return String(raw || '')
    .trim()
    .toUpperCase()
}

/** Pago de cartera dejado en bolívares: moneda BS y monto original. */
export function pagoRegistradoEnBolivares(pago: PagoMontoRegistrado): boolean {
  const mon = monedaNormalizada(pago.moneda_registro)
  if (mon !== 'BS' && mon !== 'BOLIVAR' && mon !== 'BOLIVARES') return false
  const bs = Number(pago.monto_bs_original)
  return Number.isFinite(bs) && bs > 0
}

/** Monto visible del pago: bolívares si se registró en BS; si no, USD de cartera. */
export function textoMontoPagoRegistrado(pago: PagoMontoRegistrado): string {
  if (pagoRegistradoEnBolivares(pago)) {
    return `${formatMontoBsVe(Number(pago.monto_bs_original))} Bs.`
  }
  const usd = Number(pago.monto_pagado ?? 0)
  const n = Number.isFinite(usd) ? usd : 0
  return `$${n.toFixed(2)}`
}

/** Equivalente USD aplicado a cuotas, solo cuando el pago quedó en BS. */
export function textoUsdAplicadoPagoBs(
  pago: PagoMontoRegistrado
): string | null {
  if (!pagoRegistradoEnBolivares(pago)) return null
  const usd = Number(pago.monto_pagado ?? 0)
  if (!Number.isFinite(usd)) return null
  return `Aplicado a cuotas: $${usd.toFixed(2)} USD`
}
