import { describe, expect, it } from 'vitest'

import {
  mensajeMontoRevisionManual,
  montoRequiereRevisionManual,
} from '../../src/utils/umbralRevisionManualMonto'

describe('umbralRevisionManualMonto', () => {
  it('pasa a revisión solo por encima de 400', () => {
    expect(montoRequiereRevisionManual(400)).toBe(false)
    expect(montoRequiereRevisionManual(400.01)).toBe(true)
    expect(mensajeMontoRevisionManual(450)).toContain('es superior a 400')
  })
})
