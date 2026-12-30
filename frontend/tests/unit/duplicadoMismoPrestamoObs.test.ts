import { describe, expect, it } from 'vitest'

import { observacionEsDuplicadoMismoPrestamo } from '../../src/components/cobros/DuplicadoPrestamosComparacion'

describe('observacionEsDuplicadoMismoPrestamo', () => {
  it('detecta el detalle que no admite Visto ni otra validación', () => {
    expect(
      observacionEsDuplicadoMismoPrestamo(
        'DUPLICADO MISMO PRESTAMO: ya aplicado en este crédito'
      )
    ).toBe(true)
    expect(
      observacionEsDuplicadoMismoPrestamo(
        'DUPLICADO OTRO PRESTAMO: serial en otro crédito'
      )
    ).toBe(false)
  })
})
