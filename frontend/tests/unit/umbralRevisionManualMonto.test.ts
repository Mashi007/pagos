import { describe, expect, it } from 'vitest'

import {
  mensajeMontoRevisionManual,
  montoRequiereRevisionManual,
} from '../../src/utils/umbralRevisionManualMonto'

describe('umbralRevisionManualMonto', () => {
  it('Binance pasa a revisión solo por encima de 400', () => {
    expect(montoRequiereRevisionManual(400, 'Binance')).toBe(false)
    expect(montoRequiereRevisionManual(400.01, 'BINANCE')).toBe(true)
    expect(mensajeMontoRevisionManual(450, 'Binance')).toContain(
      'es superior a 400'
    )
  })

  it('otros bancos conservan el umbral de 600', () => {
    expect(montoRequiereRevisionManual(450, 'BNC')).toBe(false)
    expect(montoRequiereRevisionManual(600, 'BNC')).toBe(true)
    expect(mensajeMontoRevisionManual(700)).toContain('igual o superior a 600')
  })
})
