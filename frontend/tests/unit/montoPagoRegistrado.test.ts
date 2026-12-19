import { describe, expect, it } from 'vitest'

import {
  pagoRegistradoEnBolivares,
  textoMontoPagoRegistrado,
  textoUsdAplicadoPagoBs,
} from '../../src/utils/montoPagoRegistrado'

describe('montoPagoRegistrado', () => {
  it('deja el pago en bolívares cuando quedó registrado en BS', () => {
    const pago = {
      monto_pagado: 1000,
      moneda_registro: 'BS',
      monto_bs_original: 800000,
    }
    expect(pagoRegistradoEnBolivares(pago)).toBe(true)
    expect(textoMontoPagoRegistrado(pago)).toBe('800.000,00 Bs.')
    expect(textoUsdAplicadoPagoBs(pago)).toBe(
      'Aplicado a cuotas: $1000.00 USD'
    )
  })

  it('muestra dólares cuando el pago no quedó en BS', () => {
    const pago = {
      monto_pagado: 150.5,
      moneda_registro: 'USD',
      monto_bs_original: null,
    }
    expect(pagoRegistradoEnBolivares(pago)).toBe(false)
    expect(textoMontoPagoRegistrado(pago)).toBe('$150.50')
    expect(textoUsdAplicadoPagoBs(pago)).toBeNull()
  })
})
